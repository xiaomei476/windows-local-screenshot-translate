"""Focused local inference, hotkey, cancellation and result-window checks."""
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageGrab, ImageTk
import app
import engine
import layout
import windows
from windows import DEFAULT_SHORTCUT, ICON, WM_TRAY, Native, parse_hotkey, u
from layout import paint, validated_replacements

work = Path(sys.argv[1]).resolve()
app.WORK = work
app.CONFIG = work / 'verify-settings.json'
# Keep an existing tray instance available while verifying the test instance.
windows.CLASS_NAME += f'Verify{os.getpid()}'
windows.MUTEX_NAME += f'Verify{os.getpid()}'
report = {'checks': [], 'inference': []}


def check(name, condition):
    assert condition, name
    report['checks'].append(name)


def wait_for(predicate, root=None, timeout=10):
    start = time.perf_counter()
    while time.perf_counter() - start < timeout:
        if root:
            root.update()
        if predicate():
            return
        time.sleep(.03)
    raise AssertionError('Wait timed out')


check('shortcut parsing', parse_hotkey('Ctrl+Shift+D') == (0x4006, ord('D')))
for text in ('D', 'Ctrl+Ctrl+D', 'Ctrl+Delete', 'Alt+F25'):
    try:
        parse_hotkey(text)
        raise AssertionError(text)
    except ValueError:
        pass
check('invalid shortcuts rejected', True)
for response in ({'message': {'content': '{"original": 4}'}},
                 {'done_reason': 'length'},
                 {'message': {'content': '{"original":"","translation":"","latex":""}'}}):
    try:
        engine.parse_result(response)
        raise AssertionError('invalid response accepted')
    except (ValueError, KeyError):
        pass
check('invalid and truncated responses rejected', True)
english_row = {'source': 'Read the whole article', 'box': [0, 0, 180, 24]}
english_echo = {'message': {'content': '{"1":"Read the whole article"}'}}
with (patch.object(engine, 'ocr_rows', return_value=([english_row], 'windows')),
      patch.object(engine, 'installed_models', return_value={engine.TEXT_MODEL, engine.MODEL}),
      patch.object(engine, 'request', return_value=english_echo) as chat):
    result = engine.translate(Image.new('RGB', (200, 25)))
    check('English echo preserves copyable OCR without a second vision request',
          result['source_only'] and result['original'] == english_row['source']
          and not result['translation'] and not result['replacements'] and chat.call_count == 1
          and chat.call_args.args[1]['model'] == engine.TEXT_MODEL)
plain_rows = [{'source': '本地截图翻译', 'box': [0, 0, 180, 24]},
              {'source': '2026-12-07', 'box': [0, 32, 180, 58]}]
with (patch.object(engine, 'ocr_rows', return_value=(plain_rows, 'rapid')),
      patch.object(engine, 'installed_models') as models, patch.object(engine, 'request') as chat):
    plain_result = engine.translate(Image.new('RGB', (200, 60)))
    check('Chinese text and numbers can be copied without calling a translation model',
          plain_result['source_only'] and plain_result['original'] == '本地截图翻译\n2026-12-07'
          and not models.called and not chat.called)
with (patch.object(engine, 'ocr_rows', return_value=([english_row], 'rapid')),
      patch.object(engine, 'installed_models', side_effect=ConnectionRefusedError)):
    offline_result = engine.translate(Image.new('RGB', (200, 25)))
    check('OCR is still copyable if the configured translation backend is unavailable',
          offline_result['source_only'] and offline_result['original'] == english_row['source']
          and 'Ollama' in offline_result['message'])
check('proxy-free loopback only', engine.ENDPOINT == 'http://127.0.0.1:11434')
cloud = (engine.cloud_endpoint('https://provider.example/v1'), 'text-model', 'test-key')
reply = {'choices': [{'message': {'content': '{"1":"阅读整篇文章"}'}, 'finish_reason': 'stop'}]}
with (patch.object(engine, 'ocr_rows', return_value=([english_row], 'rapid')),
      patch.object(engine, 'installed_models', side_effect=AssertionError('Cloud text should not need Ollama')),
      patch.object(engine.TranslationJob, 'request', return_value=reply) as transport,
      engine.TranslationJob(cloud)):
    value = engine.translate(Image.new('RGB', (200, 25)))
    path, data, _, endpoint, _ = transport.call_args.args
    payload = json.loads(data)
    check('explicit cloud selection sends text only through the configured compatible endpoint',
          value['backend'] == 'cloud' and value['translation'] == '阅读整篇文章'
          and endpoint.hostname == 'provider.example' and path == '/v1/chat/completions'
          and all(isinstance(message['content'], str) and 'images' not in message
                  for message in payload['messages']))
prose = {'source': 'The distribution of species is essential for conservation and ecological research. '
                   'Long records from museums provide evidence for changes over time in different regions.',
         'box': [0, 0, 550, 72], 'line_count': 3}
check('a summary title cannot replace a long paragraph',
      not validated_replacements([prose], {'1': '物种分布'}))
full_first = '物种分布对于保护和生态研究至关重要。'
with patch.object(engine, 'request', side_effect=[
    {'message': {'content': json.dumps({'1': full_first, '2': '记录'})}},
    {'message': {'content': json.dumps({'1': '记录'})}},
]):
    translated, _, _ = engine.translate_prose_regions([prose], engine.TEXT_MODEL)
    check('an unaccepted sentence keeps its original text instead of being erased',
          translated[0]['incomplete'] and translated[0]['text'] == (
              full_first + ' Long records from museums provide evidence for changes over time in different regions.'))
gpu_failure = urllib.error.HTTPError(engine.ENDPOINT + '/api/chat', 500, 'model failed', {},
                                     io.BytesIO(b'{"error":"llama-server CUDA load failed"}'))
inference = {'model': 'test-local-model', 'options': {'num_ctx': 3072}}
with (patch.dict(engine._prefer_cpu_until, clear=True),
      patch.object(engine, 'request', side_effect=[gpu_failure, {}, {}]) as chat):
    engine.infer(inference)
    engine.infer(inference)
    check('known GPU failure retries on CPU and short follow-up skips the failed path',
          [call.args[1]['options'].get('num_gpu') for call in chat.call_args_list] == [None, 0, 0])
affiliation = {'source': 'The office at 650 University Road (info@example.org).', 'box': [0, 0, 650, 26]}
with patch.object(engine, 'request', return_value={'message': {'content': '{"1":"大学路[[1]]号的办公室（[[2]]）。"}'}}) as chat:
    repaired, _, _ = engine.translate_regions([affiliation], engine.TEXT_MODEL)
    sent = chat.call_args.args[1]['messages'][-1]['content']
    check('protected numbers and email are restored exactly after translation',
          '[[1]]' in sent and 'info@example.org' not in sent and '650' not in sent
          and repaired[0]['text'] == '大学路650号的办公室（info@example.org）。')
contacts = {'source': 'A. Lee (lee@example.org), Univ. of Melbourne, Parkville 3010, Australia. – '
            'B. Yang, Second Office 14, Canada. – C. Chen, Princeton Univ., USA. – '
            'D. Doe, Other Institute, USA. – E. Roe, Unfamiliar Lab, Denmark.', 'box': [0, 0, 650, 72]}
with patch.object(engine, 'request') as chat:
    repaired = engine.text_translation([contacts], engine.TEXT_MODEL)
    check('affiliation lists preserve unfamiliar addresses and translate known names locally',
          not chat.called and repaired['partial']
          and 'A. Lee (lee@example.org), 墨尔本大学, Parkville 3010, 澳大利亚' in repaired['translation']
          and 'B. Yang, Second Office 14, 加拿大' in repaired['translation'])
check('region validation rejects changed measurements',
      not validated_replacements([{'source': '1% Low', 'box': [0, 0, 80, 25]}], {'1': '2%低帧'}))
reference_fixture = [
    {'source': '[1]', 'box': [8, 10, 38, 32]},
    {'source': 'Alice Smith and Jamie Lee.', 'box': [60, 10, 430, 32]},
    {'source': 'Layer normalization.', 'box': [60, 39, 300, 61]},
    {'source': 'arXiv preprint arXiv:1607.06450, 2016.', 'box': [60, 68, 450, 90]},
]
with patch.object(engine, 'request', return_value={'message': {'content': '{"1":"层归一化。"}'}}) as chat:
    value = engine.text_translation(reference_fixture, engine.TEXT_MODEL)
    fixture = Image.new('RGB', (460, 102), 'white')
    ink = ImageDraw.Draw(fixture)
    typeface = ImageFont.truetype('C:/Windows/Fonts/arial.ttf', 20)
    for region in reference_fixture:
        ink.text(region['box'][:2], region['source'], font=typeface, fill='black')
    rendered = paint(fixture, value['replacements'])
    changes = ImageChops.difference(fixture, rendered).getbbox()
    check('numbered references translate only their title and keep author and publication pixels',
          chat.call_args.args[1]['messages'][-1]['content'].endswith('1\tLayer normalization.')
          and len(value['replacements']) == 1 and changes is not None and changes[1] >= 38 and changes[3] <= 62
          and 'Alice Smith and Jamie Lee.\n层归一化。\narXiv preprint arXiv:1607.06450, 2016.' in value['translation'])
inline_reference = {'source': engine.repair_ocr_notation(
    'The data come from earlier surveys (Lee et al. 2o07; Ji et al. 2015).'),
    'box': [0, 0, 650, 40], 'prose': True}
with patch.object(engine, 'request', return_value={'message': {'content': '{"1":"这些数据来自较早的调查[[1]]。"}'}}) as chat:
    value, _, _ = engine.translate_regions([inline_reference], engine.TEXT_MODEL)
    check('inline citations are restored together with their authors and OCR-normalized years',
          '(Lee et al.' not in chat.call_args.args[1]['messages'][-1]['content']
          and '(Lee et al. 2007; Ji et al. 2015)' in value[0]['text'])
missing_row = 'A line of paper text was missed by the first OCR pass.'
surrounding = [
    {'source': 'An earlier line is aligned with the body of the paper.', 'box': [10, 10, 605, 34]},
    {'source': 'The following long line continues the body of the paper.', 'box': [10, 77, 605, 101]},
]
fixture = Image.new('RGB', (620, 105), 'white')
with patch.object(layout, 'read_rapid_ocr', return_value=[{'source': missing_row, 'box': [5, 6, 523, 30]}]) as probe:
    blank = layout.recover_rapid_gaps(fixture, surrounding)
    ImageDraw.Draw(fixture).text((10, 40), missing_row, font=ImageFont.truetype(
        'C:/Windows/Fonts/arial.ttf', 20), fill='black')
    recovered = layout.recover_rapid_gaps(fixture, surrounding)
    check('OCR gap recovery retries only visibly occupied spaces and restores page coordinates',
          blank == surrounding and probe.call_count == 1 and len(recovered) == 3
          and recovered[1]['source'] == missing_row and recovered[1]['box'] == [10, 40, 528, 64])
fused = 'modellingmethodsover226speciesfrom6regionsoftheworld,creatingthemostcomprehensive'
line = {'source': fused, 'box': [4, 2, 510, 25]}
altered = {**line}
bitmap = np.zeros((30, 520, 3), dtype=np.uint8)
layout.repair_rapid_spacing(bitmap, [line], lambda _: (
    'modelling methods over 226 species from 6 regions of the world, creating the most comprehensive'))
layout.repair_rapid_spacing(bitmap, [altered], lambda _: (
    'modelling methods over 225 species from 6 regions of the world, creating the most comprehensive'))
check('single-line OCR recovery restores spacing without altering digits or position',
      '226 species from 6 regions' in line['source'] and altered['source'] == fused and altered['box'] == line['box'])
reference = '2 O\'Neill, L. A. A review after 10 years. Immunol. Rev. 226,10-18 (2008).'
reference_row = {'source': reference.rsplit(' 226', 1)[0], 'box': [0, 0, 650, 24]}
reference_tail = {'source': '226,10-18 (2008).', 'box': [12, 25, 140, 50]}
article_links = {'source': 'Article CASPubMed PubMed Central Google Scholar', 'box': [0, 75, 550, 99]}
response = {'message': {'content': '{"1":"10年后的综述。 /no_think"}'}}
with patch.object(engine, 'request', return_value=response) as chat:
    references = engine.text_translation([reference_row, reference_tail, article_links], engine.TEXT_MODEL)
    check('reference translation sends only the title in one request',
          chat.call_count == 1 and chat.call_args.args[1]['messages'][-1]['content'].endswith(
              '1\tA review after 10 years.'))
    check('reference result preserves authors, journal and figures without model markers',
          references['translation'] == (
              "2 O'Neill, L. A. 10年后的综述。 Immunol. Rev. 226,10-18 (2008).\n"
              '文章 CAS PubMed PubMed Central Google Scholar')
          and references['citations_left'] == 0 and len(references['replacements']) == 2)

work.mkdir(parents=True, exist_ok=True)
app.CONFIG.write_text('{"shortcut":"Ctrl+Alt+D","compare":true}', encoding='utf-8')
check('previous temporary shortcut upgrades to requested default',
      app.load_config() == {'shortcut': DEFAULT_SHORTCUT, 'compare': False})
with Image.open(ICON) as icon:
    check('original icon contains tray and desktop sizes', {(16, 16), (256, 256)} <= icon.ico.sizes())
fixtures = [
    ('english', ['The motor speed is 1500 rpm.', 'Voltage: 12 V. Current: 2 A.', 'E = mc²'],
     'C:/Windows/Fonts/arial.ttf'),
    ('japanese', ['電源を切ってから作業してください。', '温度：25°C', 'a² + b² = c²'],
     'C:/Windows/Fonts/msyh.ttc'),
]
results = []
for name, lines, fontpath in fixtures:
    image = Image.new('RGB', (1000, 250), 'white')
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(fontpath, 32)
    for i, line in enumerate(lines):
        draw.text((25, 25 + 65*i), line, font=font, fill='black')
    image.save(work / f'{name}.png')
    start = time.perf_counter()
    value = engine.translate(image)
    elapsed = round(time.perf_counter() - start, 2)
    results.append(value)
    report['inference'].append({'fixture': name, 'seconds': elapsed, 'result': value})
    check(name + ' numbers retained', ('1500' if name == 'english' else '25') in value['original'])
    check(name + ' translated to Chinese', any('\u4e00' <= char <= '\u9fff' for char in value['translation']))
    check(name + ' formula returned', bool(value['latex'].strip()))

hud = Image.new('RGB', (560, 110), '#132337')
hud_draw = ImageDraw.Draw(hud)
hud_font = ImageFont.truetype('C:/Windows/Fonts/arial.ttf', 23)
for x, title, value in [(25, 'GPU', '59°C'), (206, 'FPS', '120'), (390, '1% Low', '87')]:
    hud_draw.text((x, 12), title, fill='#c8dce8', font=hud_font)
    hud_draw.text((x, 65), value, fill='#6cdfd2', font=hud_font)
hud_value = engine.translate(hud)
hud_render = paint(hud, hud_value['replacements'])
check('performance labels are translated within their own boxes',
      all(any(item['source'].startswith(source) and word in item['text']
              for item in hud_value['replacements']) for source, word in [('GPU', '显卡'), ('FPS', '帧率')]))
check('in-place image translation keeps indicator and empty-area pixels identical',
      ImageChops.difference(hud.crop((0, 54, 560, 110)),
                            hud_render.crop((0, 54, 560, 110))).getbbox() is None)
check('rendering modifies the original text pixels',
      ImageChops.difference(hud, hud_render).getbbox() is not None)
hud.save(work / 'hud-original.png')
hud_render.save(work / 'hud-translated.png')

application = app.App(native=False)
application.cloud_enabled.set(True)
application.cloud_url.set('https://provider.example/v1')
application.cloud_model.set('text-model')
application.cloud_key.set('verify-session-key')
application.apply_translation_settings()
check('cloud preference persists while the API key remains in memory',
      app.load_config()['cloud']['enabled'] and application.session_cloud[2] == 'verify-session-key'
      and 'verify-session-key' not in app.CONFIG.read_text(encoding='utf-8'))
application.cloud_enabled.set(False)
application.apply_translation_settings()
check('cloud can be switched off without restarting the tray app',
      not app.load_config()['cloud']['enabled'] and application.session_cloud is None)
application.startup_path = lambda: work / 'test-startup.lnk'
application.autostart.set(True)
application.set_autostart()
check('optional login shortcut created at selected path', application.startup_path().exists())
application.autostart.set(False)
application.set_autostart()
check('optional login shortcut removed', not application.startup_path().exists())
application.root.deiconify()
application.root.update()
time.sleep(.3)
window = application.root
ImageGrab.grab((window.winfo_rootx(), window.winfo_rooty(),
                window.winfo_rootx()+window.winfo_width(),
                window.winfo_rooty()+window.winfo_height())).save(work / 'settings-ui.png')
application.root.withdraw()
selection = (160, 250, 810, 500)
scene_bounds = (155, 175, 820, 510)
scene = Image.new('RGB', (665, 335), '#e7f0f4')
scene_draw = ImageDraw.Draw(scene)
scene_draw.rectangle((333, 0, 664, 334), fill='#303c50')
scene_draw.text((22, 235), 'Underlying window', fill='#263642',
                font=ImageFont.truetype('C:/Windows/Fonts/arial.ttf', 22))
scene_window = app.tk.Toplevel(application.root)
scene_window.overrideredirect(True)
scene_photo = ImageTk.PhotoImage(scene)
app.tk.Label(scene_window, image=scene_photo, borderwidth=0).pack()
app.position_window(scene_window, *scene_bounds[:2], *scene.size)
application.root.update()
sample_bounds = (620, 442, 621, 443)


def sample_display():
    return ImageGrab.grab(sample_bounds, include_layered_windows=True).getpixel((0, 0))


scene_pixel = (48, 60, 80)
wait_for(lambda: sample_display() == scene_pixel, application.root)
base_pixel = sample_display()
application.open_result(selection)
application.root.update()
time.sleep(.15)
waiting_pixel = sample_display()
check('waiting panel preserves underlying desktop pixels',
      base_pixel == waiting_pixel and not application.result.winfo_ismapped())
application.show_result(results[0], 2)
application.root.update()
time.sleep(.15)
glass_pixel = sample_display()
check('translated panel blends its color with the real desktop',
      all(a < c < b for a, b, c in zip(base_pixel, bytes.fromhex(app.TRANSLATION_GLASS[1:]), glass_pixel)))
ImageGrab.grab(scene_bounds, include_layered_windows=True).save(work / 'translation-glass-ui.png')
check('opens in background with translation as initial result view',
      application.root.state() == 'withdrawn' and len(application.panes.panes()) == 1)
window = application.result
check('result matches original selection in desktop pixels',
      (window.winfo_rootx(), window.winfo_rooty(), window.winfo_width(), window.winfo_height())
      == (160, 250, 650, 250))
bar = application.toolbar
check('toolbar is directly above selection',
      bar.winfo_rootx() == 160 and bar.winfo_rooty() + bar.winfo_height() < 250)
application.copy('translation')
check('copy translated text', application.root.clipboard_get() == results[0]['translation'])
application.copy('latex')
check('copy LaTeX', application.root.clipboard_get() == results[0]['latex'])
application.copy('original')
check('copy original text', application.root.clipboard_get() == results[0]['original'])
application.copy('both')
check('copy comparison', '\n\n' in application.root.clipboard_get())
source_case = app.App(native=False)
try:
    source_case.compare.set(False)
    source_case.open_result((165, 255, 550, 460))
    source_case.show_result(plain_result.copy(), .1)
    source_case.root.update()
    check('source-only result enables copying without pretending to have a translation',
          str(source_case.copy_menu_button.cget('state')) == 'normal'
          and source_case.copy_menu.entrycget(0, 'state') == 'disabled'
          and source_case.copy_menu.entrycget(2, 'state') == 'disabled')
    with patch.object(source_case.root, 'clipboard_clear'), patch.object(source_case.root, 'clipboard_append') as clipboard:
        source_case.copy_menu.invoke(1)
        check('the Original menu copies the exact recognized text',
              clipboard.call_args.args == (plain_result['original'],))
    source_case.copy_menu.invoke(5)
    source_case.root.update()
    check('source-only selection opens the original text pane even when comparison is off',
          source_case.texts['original'].winfo_ismapped() and not source_case.texts['translation'].winfo_ismapped()
          and source_case.texts['original'].get('1.0', 'end-1c') == plain_result['original'])
finally:
    source_case.quit()
application.compare.set(False)
application.toggle_compare()
application.compare.set(True)
application.toggle_compare()
check('comparison toggle', len(application.panes.panes()) == 2)
application.root.update()
window = application.result
time.sleep(.3)
ImageGrab.grab((window.winfo_rootx(), bar.winfo_rooty(),
                window.winfo_rootx()+window.winfo_width(),
                window.winfo_rooty()+window.winfo_height()), include_layered_windows=True).save(work / 'result-ui.png')
token = application.token
application.result.event_generate('<Escape>')
application.root.update()
check('Escape closes result and invalidates pending work', application.result is None and application.token > token)
check('close result also dismisses attached toolbar', application.toolbar is None)
scene_window.destroy()
application.events.put(('done', (token, results[0], 1)))
wait_for(application.events.empty, application.root)
check('late result ignored', application.result is None)
application.begin_capture()
application.root.update()
check('capture overlay visible', application.overlay is not None)
hint_positions = []
for x, y in ((80, 90), (150, 160)):
    application.follow_cursor(SimpleNamespace(x=x - application.desktop_x, y=y - application.desktop_y))
    hint_positions.append(application.canvas.coords(application.hint))
check('capture hint moves by the same distance as the pointer',
      tuple(b - a for a, b in zip(*hint_positions)) == (70, 70))
application.overlay.event_generate('<Button-3>', x=20, y=20)
application.root.update()
check('right click cancels overlay', application.overlay is None)
application.begin_capture()
application.root.update()
application.overlay.event_generate('<Escape>')
application.root.update()
check('Escape cancels overlay', application.overlay is None)
# Feed the real drag-to-model path a known on-screen fixture, and verify the crop
# before allowing it to reach the local model.
fixture_image = Image.open(work / 'english.png').convert('RGB')
application.compare.set(False)
sample_image = Image.new('RGB', (1050, 370), 'white')
sample_image.paste(fixture_image, (25, 75))
sample = app.tk.Toplevel(application.root)
sample.overrideredirect(True)
photo = ImageTk.PhotoImage(sample_image)
app.tk.Label(sample, image=photo, borderwidth=0).pack()
app.position_window(sample, 75, 25, *sample_image.size)
application.root.update()
time.sleep(.15)
application.begin_capture()
x, y = 100 - application.desktop_x, 100 - application.desktop_y
expected = (x, y, x + fixture_image.width, y + fixture_image.height)
check('screen capture matches the staged test image',
      ImageChops.difference(application.screen.crop(expected), fixture_image).getbbox() is None)
start_translation = threading.Event()
translate = app.translate


def held_translation(crop):
    if not start_translation.wait(10):
        raise RuntimeError('Timed out waiting for overlay inspection')
    return translate(crop)


app.translate = held_translation
application.press(SimpleNamespace(x=x, y=y))
application.drag(SimpleNamespace(x=expected[2], y=expected[3]))
original_overlay = application.overlay
application.release(SimpleNamespace(x=expected[2], y=expected[3]))
application.root.update()
time.sleep(.15)
preview_area = (75, 25, 1125, 395)
waiting_image = ImageGrab.grab(preview_area, include_layered_windows=True)
check('mouse release keeps the same overlay and releases pointer grab',
      application.overlay is original_overlay and original_overlay.grab_current() is None)
check('loading view keeps the selected pixels at original brightness and dims outside',
      waiting_image.getpixel((35, 310)) == (255, 255, 255) and
      waiting_image.getpixel((10, 310)) == (140, 140, 140))
border_color = tuple(bytes.fromhex(app.SELECTION_BORDER[1:]))
check('loading view renders the fixed screenshot border',
      border_color in [waiting_image.getpixel((i, 215)) for i in range(20, 25)])
waiting_image.save(work / 'waiting-selection-ui.png')
start_translation.set()
wait_for(lambda: not application.busy, application.root, timeout=180)
app.translate = translate
check('drag release renders a real local translation',
      application.data is not None and '1500' in application.data['original']
      and '电机' in application.texts['translation'].get('1.0', 'end'))
check('dragged result stays on top of the actual captured area',
      (application.result.winfo_rootx(), application.result.winfo_rooty(),
       application.result.winfo_width(), application.result.winfo_height()) == (100, 100, 1000, 250))
time.sleep(.15)
result_image = ImageGrab.grab(preview_area, include_layered_windows=True)
check('translated area stays brighter than the dimmed surroundings',
      min(result_image.getpixel((35, 310))) > max(result_image.getpixel((10, 310))))
check('selection border survives rendering the translated text',
      border_color in [result_image.getpixel((i, 215)) for i in range(20, 25)])
result_image.save(work / 'result-selection-ui.png')
check('default view is the translated image over the source',
      application.image_view.winfo_ismapped() and not application.panes.winfo_ismapped())
application.flip_compare()
application.root.update()
check('comparison keeps the original above a same-size translation',
      application.result.winfo_rootx() == 100 and application.result.winfo_rooty() == 358
      and application.result.winfo_width() == 1000 and application.result.winfo_height() == 250)
time.sleep(.15)
ImageGrab.grab((75, 75, 1125, min(680, application.result.winfo_screenheight())),
               include_layered_windows=True).save(work / 'compare-selection-ui.png')
selection = application.selection_bounds
left, top, right, floor = app.monitor_work_area(selection)
application.selection_bounds = (100, floor - 250, 1100, floor)
application.show_images()
application.root.update()
check('comparison near the screen edge fits both images and its toolbar',
      application.result.winfo_height() > 250 and application.result.winfo_rooty() >= top
      and application.toolbar.winfo_rooty() + application.toolbar.winfo_height() <= floor)
application.selection_bounds = selection
application.show_images()
application.toggle_text()
application.root.update()
check('selectable text is still available on request',
      application.panes.winfo_ismapped() and not application.image_view.winfo_ismapped())
application.toggle_text()
application.flip_compare()
application.root.update()
check('closing comparison reattaches the translated image to the source',
      application.result.winfo_rooty() == 100 and application.image_view.winfo_ismapped())
requested = queue.Queue()


def record_crop(crop):
    requested.put(crop)
    return {'original': 'updated original', 'translation': '新译文', 'latex': ''}


with patch.object(app, 'translate', side_effect=record_crop) as translate_again:
    view = application.image_view
    view.event_generate('<ButtonPress-1>', x=100, y=100, rootx=200, rooty=200)
    view.event_generate('<B1-Motion>', x=115, y=110, rootx=215, rooty=210)
    application.root.update()
    check('moving an existing result previews the new source without translating',
          translate_again.call_count == 0 and application.canvas.coords(application.selection)
          == [expected[0] + 13, expected[1] + 8, expected[2] + 17, expected[3] + 12])
    view.event_generate('<ButtonRelease-1>', x=115, y=110, rootx=215, rooty=210)
    wait_for(lambda: application.data and application.data['original'] == 'updated original',
             application.root)
    moved = (expected[0] + 15, expected[1] + 10, expected[2] + 15, expected[3] + 10)
    check('move release retranslates the moved desktop crop once',
          application.selection_bounds == (115, 110, 1115, 360)
          and translate_again.call_count == 1
          and ImageChops.difference(requested.get_nowait(), application.screen.crop(moved)).getbbox() is None)
    canvas = application.canvas
    canvas.event_generate('<ButtonPress-1>', rootx=1115, rooty=360)
    canvas.event_generate('<B1-Motion>', rootx=1095, rooty=345)
    application.root.update()
    check('resizing a corner previews without another model request', translate_again.call_count == 1)
    canvas.event_generate('<ButtonRelease-1>', rootx=1095, rooty=345)
    wait_for(lambda: translate_again.call_count == 2 and not application.busy, application.root)
    check('resize release translates the new bounds and keeps the same overlay',
          application.selection_bounds == (115, 110, 1095, 345)
          and requested.get_nowait().size == (980, 235) and application.overlay is original_overlay)
started = threading.Event()
finish_old = threading.Event()


def slow_crop(crop):
    requested.put(crop.size)
    if not started.is_set():
        started.set()
        if not finish_old.wait(10):
            raise RuntimeError('Old translation did not finish in time')
        return {'original': 'old area', 'translation': '旧译文', 'latex': ''}
    return {'original': 'latest area', 'translation': '最新译文', 'latex': ''}


with patch.object(app, 'translate', side_effect=slow_crop) as translate_latest:
    application.translate_selection(tuple(coord - origin for coord, origin in zip(
        application.selection_bounds, (application.desktop_x, application.desktop_y) * 2)))
    wait_for(started.is_set, application.root)
    canvas.event_generate('<ButtonPress-1>', rootx=1095, rooty=345)
    canvas.event_generate('<B1-Motion>', rootx=1075, rooty=335)
    canvas.event_generate('<ButtonRelease-1>', rootx=1075, rooty=335)
    check('in-flight translation allows resizing and defers the replacement',
          application.selection_bounds == (115, 110, 1075, 335)
          and translate_latest.call_count == 1)
    canvas.event_generate('<ButtonPress-1>', rootx=1075, rooty=335)
    canvas.event_generate('<B1-Motion>', rootx=1065, rooty=330)
    finish_old.set()
    wait_for(lambda: not application.busy, application.root)
    check('old result cannot appear or start a replacement during a drag',
          application.data is None and translate_latest.call_count == 1)
    canvas.event_generate('<ButtonRelease-1>', rootx=1065, rooty=330)
    wait_for(lambda: application.data is not None, application.root)
    check('only the latest released selection gets a translation',
          translate_latest.call_count == 2 and application.data['original'] == 'latest area'
          and requested.get_nowait() == (980, 235) and requested.get_nowait() == (950, 220))
original_overlay.event_generate('<Button-3>', x=20, y=20)
application.root.update()
check('right click on the dimmed overlay closes the entire translation view',
      application.overlay is application.result is application.toolbar is None)
sample.destroy()
application.quit()

events = queue.Queue()
native = Native(events, 'Ctrl+Alt+Shift+F10')
try:
    check('no existing translator instance during verification', not native.duplicate)
    native.start()
    wait_for(lambda: native.registered)
    check('global shortcut registered', native.registered)
    check('custom tray icon loaded by Windows', bool(native.custom_icon))
    u.PostMessageW(native.hwnd, WM_TRAY, 1, 0x0202)
    time.sleep(.1)
    check('tray left click does not trigger capture', all(item[0] != 'capture' for item in list(events.queue)))
    mods, vk = parse_hotkey('Ctrl+Alt+Shift+F10')
    check('shortcut conflict detected by Windows', not u.RegisterHotKey(None, 777, mods, vk))
    u.PostMessageW(native.hwnd, 0x0312, native.binding, 0)
    wait_for(lambda: any(item[0] == 'capture' for item in list(events.queue)))
    check('global hotkey message reaches app queue', True)
    while not events.empty():
        events.get_nowait()
    # Windows keyboard events exercise the OS hotkey route with our reserved key.
    for key in (0x11, 0x12, 0x10, vk):
        u.keybd_event(key, 0, 0, 0)
    for key in (vk, 0x10, 0x12, 0x11):
        u.keybd_event(key, 0, 2, 0)
    wait_for(lambda: any(item[0] == 'capture' for item in list(events.queue)))
    check('Windows keyboard events trigger global shortcut', True)
    # Another binding is temporarily occupied: failure must preserve old binding.
    mods2, vk2 = parse_hotkey('Ctrl+Alt+Shift+F11')
    check('test conflict binding reserved', bool(u.RegisterHotKey(None, 778, mods2, vk2)))
    native.configure('Ctrl+Alt+Shift+F11')
    wait_for(lambda: any(item[0] == 'hotkey_error' for item in list(events.queue)))
    check('failed hotkey change retains old binding', native.shortcut == 'Ctrl+Alt+Shift+F10')
    u.UnregisterHotKey(None, 778)
finally:
    native.stop()
check('tray shutdown releases registered shortcut', bool(u.RegisterHotKey(None, 779, mods, vk)))
u.UnregisterHotKey(None, 779)


class GuiThreadInfo(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('flags', wintypes.DWORD),
                *[(name, wintypes.HWND) for name in ('active', 'focus', 'capture', 'menu', 'move', 'caret')],
                ('caret_rect', wintypes.RECT)]


u.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GuiThreadInfo)]
u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u.GetMenuItemRect.argtypes = [wintypes.HWND, wintypes.HMENU, wintypes.UINT, ctypes.POINTER(wintypes.RECT)]
app.save_config({'shortcut': 'Ctrl+Alt+Shift+F10', 'compare': False})
resident = app.App()
wait_for(lambda: resident.native.registered, resident.root)
check('resident process starts with settings hidden', resident.root.state() == 'withdrawn')
hwnd = resident.native.hwnd
thread_id = u.GetWindowThreadProcessId(hwnd, None)
track_menu = u.TrackPopupMenu
active_menu = []


def track_test_menu(menu, *args):
    active_menu.append(menu)
    return track_menu(menu, *args)


u.TrackPopupMenu = track_test_menu


def own_menu_open():
    info = GuiThreadInfo(ctypes.sizeof(GuiThreadInfo))
    return u.GetGUIThreadInfo(thread_id, ctypes.byref(info)) and info.menu == hwnd and info.flags & 4


try:
    u.PostMessageW(hwnd, WM_TRAY, 1, 0x0205)
    wait_for(own_menu_open, resident.root)
    check('tray right click opens native context menu', True)
    rect = wintypes.RECT()
    wait_for(lambda: active_menu and u.GetMenuItemRect(None, active_menu[-1], 2, ctypes.byref(rect)),
             resident.root)
    previous_cursor = app.cursor_pos()
    exit_center = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    u.SetCursorPos(*exit_center)
    u.mouse_event(2, 0, 0, 0, 0)
    u.mouse_event(4, 0, 0, 0, 0)

    def exited():
        return not resident.native.thread.is_alive()

    deadline = time.perf_counter() + 4
    while not exited() and time.perf_counter() < deadline:
        resident.root.update()
        time.sleep(.03)
    check('choosing Exit closes resident window and native thread', exited() and resident.native.hwnd is None)
finally:
    u.TrackPopupMenu = track_menu
    if 'exit_center' in globals() and app.cursor_pos() == exit_center:
        u.SetCursorPos(*previous_cursor)
    if resident.native.hwnd:
        if own_menu_open():
            u.keybd_event(0x1B, 0, 0, 0)
            u.keybd_event(0x1B, 0, 2, 0)
            time.sleep(.1)
        resident.quit()

(work / 'verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(report, ensure_ascii=False, indent=2))

#!/usr/bin/env python3
"""Build the NIR illustrations; no firmware or device access.

Coordinates and stroke widths are in millimetres. Form 1 dimensions follow
GOST R 2.104-2023, appendix B; the A3 frame is 20/5/5/5 mm.
"""
from pathlib import Path
from html import escape
import base64
import csv
import argparse

HERE = Path(__file__).resolve().parent
CIRCUIT = HERE.parent / "circuit"
ASSETS = HERE / "assets"
FONT = base64.b64encode((ASSETS / "OpenGOSTtypeB-Regular.ttf").read_bytes()).decode()
STYLE = f"""@font-face{{font-family:OpenGOST;src:url(data:font/ttf;base64,{FONT})}}
text{{font-family:OpenGOST,sans-serif;fill:#000}}
.main{{fill:none;stroke:#000;stroke-width:.7}}
.thin{{fill:none;stroke:#000;stroke-width:.35}}
.wire{{fill:none;stroke:#000;stroke-width:.5}}
"""


class Drawing:
    def __init__(self, width=420, height=297):
        self.width, self.height = width, height
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}mm" '
            f'height="{height}mm" viewBox="0 0 {width} {height}">',
            f"<style>{STYLE}</style>",
            '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
            'markerWidth="5" markerHeight="5" orient="auto-start-reverse">'
            '<path d="M0 0L10 5L0 10Z"/></marker></defs>',
            f'<rect width="{width}" height="{height}" fill="white"/>',
        ]

    def line(self, x1, y1, x2, y2, cls="thin", arrow=False):
        end = ' marker-end="url(#arrow)"' if arrow else ""
        self.parts.append(f'<path class="{cls}" d="M{x1},{y1}L{x2},{y2}"{end}/>')

    def path(self, d, cls="thin", arrow=False):
        end = ' marker-end="url(#arrow)"' if arrow else ""
        self.parts.append(f'<path class="{cls}" d="{d}"{end}/>')

    def rect(self, x, y, width, height, cls="main"):
        self.parts.append(
            f'<rect class="{cls}" x="{x}" y="{y}" width="{width}" height="{height}"/>'
        )

    def text(self, x, y, value, size=4, anchor="start", rotate=None):
        transform = f' transform="rotate({rotate} {x} {y})"' if rotate else ""
        self.parts.append(
            f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}"'
            f'{transform}>{escape(str(value))}</text>'
        )

    def lines(self, x, y, values, size=4, leading=6, anchor="start"):
        for i, value in enumerate(values):
            self.text(x, y + i * leading, value, size, anchor)

    def box(self, x, y, width, height, lines, size=4.5):
        self.rect(x, y, width, height)
        leading = size * 1.5
        first = y + height / 2 - (len(lines) - 1) * leading / 2 + size / 3
        self.lines(x + width / 2, first, lines, size, leading, "middle")

    def image(self, x, y, width, height, path):
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".svg": "image/svg+xml",
        }.get(path.suffix.lower(), "application/octet-stream")
        data = base64.b64encode(path.read_bytes()).decode()
        self.parts.append(
            f'<image x="{x}" y="{y}" width="{width}" height="{height}" '
            f'preserveAspectRatio="xMidYMid meet" href="data:{mime};base64,{data}"/>'
        )

    def frame(self, number, title, designation=None, total=5):
        self.rect(20, 5, 395, 287)
        code = designation or f"НИР.VKR.0{number}"
        # Additional field 26: designation rotated 180° on landscape A3.
        self.rect(20, 5, 70, 14)
        self.text(55, 10.5, code, 4, "middle", 180)
        # Main inscription: 185 x 55 mm. Left grid: 7+10+23+15+10;
        # right fields: title 70 mm, literature/mass/scale 15+17+18.
        x, y = 230, 237
        self.rect(x, y, 185, 55)
        for dx in (7, 17, 40, 55, 65):
            self.line(x + dx, y, x + dx, 292)
        for dy in (5, 10, 15, 20, 25, 30, 35, 40, 45, 50):
            self.line(x, y + dy, x + 65, y + dy)
        # Designation 15 mm; title 25 mm; document type 15 mm.
        self.line(295, 252, 415, 252, "main")
        self.line(405, 237, 405, 252)
        self.line(405, 242, 415, 242)
        self.line(295, 277, 365, 277, "main")
        self.line(365, 252, 365, 292, "main")
        self.line(365, 257, 415, 257)
        self.line(365, 272, 415, 272)
        self.line(365, 277, 415, 277)
        self.line(380, 252, 380, 272)
        self.line(397, 252, 397, 272)
        self.line(370, 257, 370, 272)
        self.line(375, 257, 375, 272)
        self.line(385, 272, 385, 277)
        # Revision rows are deliberately unsigned.
        for xx, label in zip((233.5, 242, 258.5, 277.5, 290), ("Изм.", "Лист", "№ докум.", "Подп.", "Дата")):
            self.text(xx, 260.5, label, 2.5, "middle")
        for yy, label in zip((265.5, 270.5, 275.5, 285.5, 290.5),
                             ("Разраб.", "Пров.", "Т. контр.", "Н. контр.", "Утв.")):
            # Merge the first two left columns visually for role labels.
            self.parts.append(f'<rect x="230.4" y="{yy-3.2}" width="16.2" height="4.1" fill="white"/>')
            self.text(231, yy, label, 2.7)
        self.text(350, 246.5, code, 5, "middle")
        self.text(410, 240.5, "Вер.", 2.5, "middle")
        self.text(410, 248.5, "1", 3.5, "middle")
        title_lines = title if isinstance(title, list) else [title]
        self.lines(330, 261 if len(title_lines) == 2 else 266, title_lines, 4.2, 6.5, "middle")
        # Field 3 (material) is not applicable to these diagrams.
        self.text(372.5, 255.5, "Лит.", 2.8, "middle")
        self.text(388.5, 255.5, "Масса", 2.8, "middle")
        self.text(406, 255.5, "Масштаб", 2.8, "middle")
        self.text(375, 275.5, f"Лист {number}", 2.8, "middle")
        self.text(400, 275.5, f"Листов {total}", 2.8, "middle")
        self.lines(390, 283, ["МГТУ", "им. Н. Э. Баумана"], 3, 5, "middle")
        # Inventory columns outside the main frame, five standard field heights.
        self.rect(8, 147, 12, 145, "thin")
        self.line(13, 147, 13, 292)
        yy = 292
        for height, label in ((25, "Инв. № подл."), (35, "Подп. и дата"),
                              (25, "Взам. инв. №"), (25, "Инв. № дубл."),
                              (35, "Подп. и дата")):
            self.line(8, yy-height, 20, yy-height)
            self.text(11.5, yy-height/2, label, 2.5, "middle", -90)
            yy -= height
        self.text(406, 296, "А3", 2.5, "middle")
        self.text(205, 296, "Формат 420 × 297 мм", 2.5, "middle")

    def save(self, path):
        path.write_text("\n".join(self.parts) + "\n</svg>\n", encoding="utf-8")


def heading(d, title, subtitle):
    d.text(217.5, 19, title, 7, "middle")
    d.text(217.5, 29, subtitle, 4, "middle")
    d.line(27, 35, 408, 35)


def notes(d, values):
    d.lines(27, 246, values, 3.5, 6)


def architecture():
    d = Drawing(220, 112)
    d.box(3, 17, 34, 31, ["ADXL345", "XYZ · 800 Гц"], 4)
    d.box(47, 17, 48, 31, ["ESP32-S3", "датчик"], 4)
    d.box(108, 17, 48, 31, ["ESP32-S3", "USB-приёмник"], 4)
    d.line(37, 32, 47, 32, arrow=True)
    d.line(95, 32, 108, 32, arrow=True)
    d.text(101, 26, "ESP-NOW · TX/RX", 2.6, "middle")
    d.text(70, 56, "MAC 14:C1:9F:42:94:B4", 3, "middle")
    d.text(132, 56, "MAC 14:C1:9F:41:84:68", 3, "middle")
    d.box(164, 17, 51, 31, ["Raspberry Pi", "сервер"], 4)
    d.parts.append('<path d="M156 32H164" class="thin" stroke-dasharray="3 2" marker-end="url(#arrow)"/>')
    d.text(160, 25, "USB", 2.8, "middle")
    d.parts.append('<path d="M189 48V73H135" class="thin" stroke-dasharray="3 2" marker-end="url(#arrow)"/>')
    d.text(176, 65, "Ethernet", 3, "middle")
    d.box(67, 76, 94, 25, ["Приём / DSP / БД", "браузерная визуализация"], 4)
    d.text(110, 100, "Обе ESP по USB к Mac; защищённая TX/RX-пара проверена.", 3.3, "middle")
    d.text(110, 108, "Пунктир — прямой USB/Pi/Ethernet-маршрут ещё не проверен.", 3.1, "middle")
    d.save(ASSETS / "architecture.svg")


def strategy_figure():
    """Three distinct research strategies; no performance claims or invented data."""
    svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 440" role="img" aria-labelledby="t d">
<title id="t">Три стратегии обработки</title><desc id="d">Сравниваются вычислительный маршрут и место обучения модели.</desc>
<style>@font-face{font-family:OpenGOST;src:url(data:font/ttf;base64,{FONT_B64})}text{font-family:OpenGOST,serif;fill:#111}.k{font-size:25px;font-weight:bold}.s{font-size:19px}.n{fill:#f5f5f5;stroke:#111;stroke-width:2}.a{stroke:#111;stroke-width:3;fill:none;marker-end:url(#m)}.accent{fill:#dbe6ed;stroke:#111;stroke-width:2}</style>
<defs><marker id="m" markerWidth="9" markerHeight="9" refX="8" refY="4" orient="auto"><path d="M0 0L8 4 0 8z"/></marker></defs>
<rect width="1200" height="440" fill="white"/>
<text x="40" y="48" class="k">А · Непрерывный исходный ряд</text><text x="40" y="82" class="s">ESP датчика → ESP-NOW → USB-приёмник → сервер (планируемый тракт)</text>
<rect x="40" y="115" width="1120" height="70" rx="12" class="n"/><text x="600" y="158" text-anchor="middle" class="s">Raw XYZ → серверная обработка и инференс → результат в браузере</text>
<text x="40" y="242" class="k">Б · Серверное обучение → локальный расчёт</text><text x="40" y="276" class="s">Временная передача XYZ → коэффициенты модели → ESP рассчитывает результат</text>
<rect x="40" y="308" width="330" height="72" rx="12" class="accent"/><text x="205" y="350" text-anchor="middle" class="s">Обучение на сервере</text>
<path d="M370 344H470" class="a"/><rect x="485" y="308" width="280" height="72" rx="12" class="n"/><text x="625" y="350" text-anchor="middle" class="s">Коэффициенты → ESP</text>
<path d="M765 344H860" class="a"/><rect x="875" y="308" width="285" height="72" rx="12" class="accent"/><text x="1017" y="340" text-anchor="middle" class="s">Локальный</text><text x="1017" y="365" text-anchor="middle" class="s">инференс</text>
<text x="40" y="420" class="s">В · Предварительная формула / модель на ESP → только результат; серверного обучения нет.</text></svg>'''
    (ASSETS / "three-strategies.svg").write_text(svg.replace("{FONT_B64}", FONT), encoding="utf-8")


def math_pipeline_figure():
    svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 300" role="img" aria-labelledby="t">
<title id="t">Математическая цепочка обработки вибрационного окна</title>
<style>@font-face{font-family:OpenGOST;src:url(data:font/ttf;base64,{FONT_B64})}text{font-family:OpenGOST,serif;fill:#111}.b{fill:#f4f4f4;stroke:#111;stroke-width:2}.h{font-size:21px;font-weight:bold}.s{font-size:17px}.l{stroke:#111;stroke-width:3;marker-end:url(#m)}</style>
<defs><marker id="m" markerWidth="9" markerHeight="9" refX="8" refY="4" orient="auto"><path d="M0 0L8 4 0 8z"/></marker></defs><rect width="1200" height="300" fill="white"/>
<g text-anchor="middle"><rect x="20" y="65" width="190" height="145" rx="10" class="b"/><text x="115" y="105" class="h">Сбор</text><text x="115" y="145" class="s">XYZ, 800 Гц</text><text x="115" y="177" class="s">единые метки</text>
<rect x="260" y="65" width="190" height="145" rx="10" class="b"/><text x="355" y="105" class="h">Окно</text><text x="355" y="145" class="s">N = 2048</text><text x="355" y="177" class="s">T = 2,56 с</text>
<rect x="500" y="65" width="190" height="145" rx="10" class="b"/><text x="595" y="105" class="h">Признаки</text><text x="595" y="145" class="s">Удаление среднего</text><text x="595" y="177" class="s">Hann / спектр / RMS</text>
<rect x="740" y="65" width="190" height="145" rx="10" class="b"/><text x="835" y="105" class="h">Формула / эталон</text><text x="835" y="145" class="s">метрика отклонения</text><text x="835" y="177" class="s">режимно-зависимая</text>
<rect x="980" y="65" width="200" height="145" rx="10" class="b"/><text x="1080" y="105" class="h">Сравнение</text><text x="1080" y="145" class="s">А / Б / В</text><text x="1080" y="177" class="s">одни окна и метки</text></g>
<path d="M210 137H250M450 137H490M690 137H730M930 137H970" class="l"/>
<text x="600" y="255" text-anchor="middle" class="s">Δf = fs / N = 0,390625 Гц · 400 Гц — частота Найквиста, не рабочая граница</text></svg>'''
    (ASSETS / "math-pipeline.svg").write_text(svg.replace("{FONT_B64}", FONT), encoding="utf-8")


def chart_svg(filename, title, x_label, y_label, series, *, band=None, note="Моделирование"):
    """Render supplied CSV columns as an original, explicitly qualified chart."""
    width, height = 1200, 520
    left, top, plot_w, plot_h = 90, 85, 1030, 330
    points = [(float(x), float(y)) for x, y in series[0][1]]
    xs = [p[0] for p in points]
    all_y = [float(y) for _, values in series for _, y in values]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(all_y), max(all_y)
    pad = (ymax-ymin)*.08 or 1
    ymin, ymax = (0, ymax+pad) if ymin >= 0 else (ymin-pad, ymax+pad)
    xmap = lambda x: left+(float(x)-xmin)/(xmax-xmin)*plot_w
    ymap = lambda y: top+plot_h-(float(y)-ymin)/(ymax-ymin)*plot_h
    colors = ("#176b76", "#c0613c", "#6d6591", "#879b43")
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}"><style>@font-face{{font-family:OpenGOST;src:url(data:font/ttf;base64,{FONT})}}text{{font-family:OpenGOST,serif;fill:#111}}.grid{{stroke:#c8c8c1;stroke-width:1}}.axis{{stroke:#222;stroke-width:2;fill:none}}</style><rect width="{width}" height="{height}" fill="white"/>',
           f'<text x="500" y="38" text-anchor="middle" font-size="25" font-weight="bold">{escape(title)}</text>']
    if band:
        x1, x2 = xmap(band[0]), xmap(band[1])
        out.append(f'<rect x="{x1}" y="{top}" width="{x2-x1}" height="{plot_h}" fill="#e5eee3"/>')
        out.append(f'<text x="{(x1+x2)/2}" y="{top+20}" text-anchor="middle" font-size="16">10–200 Hz рабочая полоса</text>')
    for i in range(6):
        y=top+plot_h*i/5
        val=ymax-(ymax-ymin)*i/5
        out.append(f'<path d="M{left} {y}H{left+plot_w}" class="grid"/><text x="{left-12}" y="{y+5}" text-anchor="end" font-size="15">{val:.3g}</text>')
    for i in range(6):
        x=left+plot_w*i/5; val=xmin+(xmax-xmin)*i/5
        out.append(f'<path d="M{x} {top}V{top+plot_h}" class="grid"/><text x="{x}" y="{top+plot_h+26}" text-anchor="middle" font-size="15">{val:.3g}</text>')
    out.append(f'<path d="M{left} {top}V{top+plot_h}H{left+plot_w}" class="axis"/>')
    for j,(label,values) in enumerate(series):
        pts=" ".join(f'{xmap(x):.2f},{ymap(y):.2f}' for x,y in values)
        out.append(f'<polyline points="{pts}" fill="none" stroke="{colors[j%len(colors)]}" stroke-width="2.6"/>')
        lx=left+12+j*205
        out.append(f'<path d="M{lx} {top+plot_h+62}h32" stroke="{colors[j%len(colors)]}" stroke-width="3"/><text x="{lx+40}" y="{top+plot_h+68}" font-size="16">{escape(label)}</text>')
    out.append(f'<text x="{left+plot_w/2}" y="500" text-anchor="middle" font-size="18">{escape(x_label)}</text><text transform="translate(27 {top+plot_h/2}) rotate(-90)" text-anchor="middle" font-size="18">{escape(y_label)}</text>')
    out.append(f'<text x="965" y="30" text-anchor="end" font-size="16" font-weight="bold">{escape(note)}</text></svg>')
    (ASSETS/filename).write_text("".join(out), encoding="utf-8")


def csv_series(filename, xcol, ycols):
    with (HERE/"data"/filename).open(encoding="utf-8", newline="") as f:
        rows=list(csv.DictReader(f))
    def xv(index, row):
        return float(index+1) if xcol == "index" else float(row[xcol])
    return [(label,[(xv(i,row),float(row[col])) for i,row in enumerate(rows)]) for label,col in ycols]


def charts():
    chart_svg("model-signal.svg", "Синтетический пример: окно XYZ", "Время, с", "Ускорение, g",
              csv_series("wave.csv","time_s",[("X","x_g"),("Y","y_g"),("Z","z_g")]))
    chart_svg("model-spectrum.svg", "Синтетический пример: спектр Hann", "Частота, Гц", "Амплитуда, g",
              csv_series("spectrum.csv","frequency_Hz",[("X","x_amplitude_g"),("Y","y_amplitude_g"),("Z","z_amplitude_g")]),
              band=(10,200))
    chart_svg("model-score.svg", "Синтетические окна: кандидат оценки S", "Номер примера", "Оценка S",
              csv_series("math-score.csv","index",[("score","max_positive_z")]), note="Моделирование · не испытание")
    chart_svg("bench-signal.svg", "ADXL345 · первые 400 из 2048 отсчётов окна", "Номинальное время, с", "Ускорение после удаления среднего, g",
              csv_series("bench-wave.csv","nominal_time_s",[("X","x_demeaned_g"),("Y","y_demeaned_g"),("Z","z_demeaned_g")]),
              band=None, note="0,5 с · настольная запись, не мотор")
    chart_svg("motor-orders.svg", "Оборотные частоты: расчётные порядки", "Частота вращения, об/мин", "Частота, Гц",
              csv_series("motor-orders.csv","rpm",[("1×","1X_Hz"),("2×","2X_Hz"),("3×","3X_Hz")]),
              note="Расчёт по RPM · не измерение")
    chart_svg("mechanical-response.svg", "Отклик модели SDOF", "Частота, Гц", "Ускорение, м/с²",
              csv_series("transfer.csv","frequency_Hz",[("модельный отклик","acceleration_m_s2")]),
              note="Моделирование · не моторный опыт")
    mechanical_diagram()
    motor_mounting_diagram()


def mechanical_diagram():
    svg=f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 430" role="img" aria-labelledby="t"><title id="t">Схематическая установка акселерометра и модель SDOF</title>
<style>@font-face{{font-family:OpenGOST;src:url(data:font/ttf;base64,{FONT})}}text{{font-family:OpenGOST,serif;fill:#111}}.line{{fill:none;stroke:#222;stroke-width:4}}.body{{fill:#e5e9e4;stroke:#222;stroke-width:3}}</style>
<rect width="1000" height="430" fill="white"/><text x="250" y="42" text-anchor="middle" font-size="24" font-weight="bold">Схема точки измерения</text><text x="740" y="42" text-anchor="middle" font-size="24" font-weight="bold">Одномассовая модель</text>
<rect x="70" y="275" width="360" height="65" class="body"/><text x="250" y="315" text-anchor="middle" font-size="22">корпус / опора двигателя</text>
<rect x="205" y="195" width="90" height="52" rx="5" class="body"/><text x="250" y="228" text-anchor="middle" font-size="20">ADXL345</text><path d="M250 247V275" class="line"/>
<path d="M650 105V150l-20 15 40 20-40 20 40 20-20 15v45" class="line"/><path d="M600 290H700" class="line"/><rect x="610" y="290" width="80" height="55" class="body"/><text x="650" y="325" text-anchor="middle" font-size="21">m</text>
<path d="M795 120V150l-18 15 36 20-36 20 36 20-18 15v42" class="line"/><path d="M750 285H840" class="line"/><rect x="755" y="285" width="80" height="55" class="body"/><text x="795" y="320" text-anchor="middle" font-size="19">c</text>
<path d="M650 104H795" class="line"/><path d="M650 354H795" class="line"/><text x="720" y="84" text-anchor="middle" font-size="19">основание y(t)</text><text x="720" y="386" text-anchor="middle" font-size="18">k, c, m → собственная частота и демпфирование</text>
<text x="250" y="380" text-anchor="middle" font-size="17">Схема точки крепления, не фото и не испытательный стенд</text></svg>'''
    (ASSETS/"mechanical-model.svg").write_text(svg,encoding="utf-8")


def motor_mounting_diagram():
    svg=f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 430" role="img" aria-labelledby="t"><title id="t">Схема крепления вибродатчика на корпусе машины</title>
<style>@font-face{{font-family:OpenGOST;src:url(data:font/ttf;base64,{FONT})}}text{{font-family:OpenGOST,serif;fill:#111}}.obj{{fill:#e6e8e2;stroke:#202020;stroke-width:3}}.thin{{fill:none;stroke:#202020;stroke-width:3}}</style>
<rect width="1000" height="430" fill="white"/><text x="500" y="42" text-anchor="middle" font-size="25" font-weight="bold">Схема точки монтажа</text>
<rect x="125" y="125" width="525" height="205" rx="32" class="obj"/><path d="M650 155H760V300H650" class="thin"/>
<circle cx="225" cy="180" r="12" fill="#fff" stroke="#222" stroke-width="3"/><circle cx="550" cy="180" r="12" fill="#fff" stroke="#222" stroke-width="3"/>
<rect x="330" y="92" width="125" height="34" rx="4" fill="#d7e2c4" stroke="#222" stroke-width="3"/><text x="392" y="116" text-anchor="middle" font-size="19">ADXL345</text><path d="M392 126V145" class="thin"/>
<text x="390" y="235" text-anchor="middle" font-size="24">корпус машины / опора</text><path d="M392 65V90" class="thin"/><text x="392" y="59" text-anchor="middle" font-size="18">жёсткий контакт датчика</text>
<path d="M170 355H620" class="thin"/><text x="395" y="385" text-anchor="middle" font-size="18">фиксировать положение и ориентацию осей XYZ</text>
<text x="812" y="186" text-anchor="middle" font-size="18">СХЕМА</text><text x="812" y="214" text-anchor="middle" font-size="18">не фото</text><text x="812" y="242" text-anchor="middle" font-size="18">монтажа</text></svg>'''
    (ASSETS/"motor-mounting.svg").write_text(svg,encoding="utf-8")


def circuit():
    d = Drawing()
    d.frame(1, ["Узел датчика.", "Схема соединений"], "НИР.VKR.01 Э4", 1)
    heading(d, "СХЕМА ЭЛЕКТРИЧЕСКАЯ СОЕДИНЕНИЙ", "ESP32-S3 N16R8 — ADXL345 — NiceRF LoRa1262-868")
    # Blocks are modules, not bare IC packages. Pins are named by their
    # functional board labels; undocumented connector numbering is not invented.
    d.rect(37, 59, 65, 100)
    d.rect(164, 49, 85, 165)
    d.rect(316, 49, 76, 130)
    d.lines(69.5, 53, ["A2  ADXL345"], 5, anchor="middle")
    d.lines(206.5, 42, ["A1  ESP32-S3 N16R8"], 5, anchor="middle")
    d.lines(354, 42, ["A3  LoRa1262-868"], 5, anchor="middle")
    left = [("SDI", "GPIO7", 76), ("SDO", "GPIO6", 89),
            ("SCLK", "GPIO15", 102), ("CS", "GPIO4", 115),
            ("INT1", "GPIO5", 128)]
    for pin, gpio, y in left:
        d.text(98, y-2, pin, 4, "end")
        d.text(168, y-2, gpio, 4)
        d.line(102, y, 164, y, "wire")
    d.text(132, 68, "SPI датчика", 4, "middle")
    right = [("GPIO10", "MOSI", 63), ("GPIO9", "MISO", 77),
             ("GPIO11", "SCK", 91), ("GPIO12", "NSS", 105),
             ("GPIO13", "NRESET", 119), ("GPIO8", "BUSY", 133),
             ("GPIO14", "DIO1", 147)]
    for gpio, pin, y in right:
        d.text(245, y-2, gpio, 4, "end")
        d.text(320, y-2, pin, 4)
        d.line(249, y, 316, y, "wire")
    d.text(281, 55, "SPI радиомодуля", 4, "middle")
    # Power nets identified by names; branches contain explicit junction dots.
    for x, top, label in ((49, 159, "VCC"), (183, 214, "3V3"), (331, 179, "VCC")):
        d.line(x, top, x, 223, "wire")
        d.text(x+2, top-3, label, 3.5)
    d.line(49, 223, 331, 223, "wire")
    d.text(49, 220, "+3,3 В", 3.5)
    for x, top, label in ((87, 159, "GND"), (229, 214, "GND"), (379, 179, "GND")):
        d.line(x, top, x, 230, "wire")
        d.text(x-2, top-3, label, 3.5, "end")
    d.line(87, 230, 379, 230, "wire")
    d.text(93, 228, "GND общий", 3.5)
    d.parts.append('<circle cx="183" cy="223" r="1"/><circle cx="229" cy="230" r="1"/>')
    d.text(206.5, 183, "USB: питание", 4, "middle")
    d.text(206.5, 191, "и настройка", 4, "middle")
    d.text(69.5, 144, "INT2 — не подключён", 3.5, "middle")
    d.text(354, 163, "DIO3 — внешне не подключён", 3.3, "middle")
    # Antenna on the module RF output.
    d.text(389, 171, "ANT", 3.5, "end")
    d.path("M392 173H402V159", "wire")
    d.path("M397 153L402 159L407 153", "wire")
    d.text(402, 183, "WA1", 3.5, "middle")
    notes(d, [
        "1. Показаны функциональные выводы модулей, не номера",
        "контактов корпусов микросхем. Пересечение без точки —",
        "не соединение. Рекомендуемые элементы не добавлены",
        "как якобы установленные; R/C проверять по монтажу.",
        "2. GPIO: include/config.h; src/lora_probe.cpp, версия 3.0.7.",
        "3. Схема по проекту; прозвонка монтажа не выполнена.",
        "Исходные фото и прежний рисунок сохранены в docs/circuit/.",
    ])
    d.save(CIRCUIT / "sensor-connections-gost.svg")
    (CIRCUIT / "sensor-connections-gost.html").write_text(
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        '<title>Схема соединений датчика</title><style>'
        '@page{size:A3 landscape;margin:0}body{margin:0}svg{display:block;width:420mm;height:297mm}'
        '</style>' + "\n".join(d.parts) + "</svg></html>", encoding="utf-8"
    )
    return d


def sheets():
    charts()
    result = []
    d = Drawing()
    d.frame(1, ["Актуальность.", "Постановка задачи"])
    heading(d, "МОНИТОРИНГ ВИБРАЦИИ ПРИ 800 ГЦ", "НИР · состояние иллюстраций и расчётов на 18.11.2026")
    d.text(29, 47, "Цель исследования", 5)
    d.lines(29, 57, [
        "Сравнить три математические стратегии обработки вибрационного ряда",
        "и обосновать размещение вычислений при ограниченном канале связи.",
    ], 4.8, 8)
    d.box(29, 82, 112, 38, ["Сбор", "ADXL345 · XYZ · 800 Гц", "3 оси × 2 байта"], 5)
    d.box(158, 82, 112, 38, ["Передача", "сырой ряд / признаки / вывод", "разные требования к каналу"], 5)
    d.box(287, 82, 112, 38, ["Вывод", "обнаружение отклонения", "не диагноз неисправности"], 5)
    d.line(141, 101, 158, 101, arrow=True)
    d.line(270, 101, 287, 101, arrow=True)
    d.text(214, 140, "800 × 3 × 2 = 4800 байт/с = 38,4 кбит/с", 7, "middle")
    d.lines(29, 160, [
        "Критерии сравнения: точность score на одинаковых синтетических/измеренных",
        "записях; вычислительная нагрузка; трафик; задержка; доставка.",
        "Первичные расчёты используют только синтетические данные.",
        "Эксплуатационные испытания датчика и приложения ещё не завершены.",
        "Цель — формула и сравнение моделей, не новая аппаратная платформа.",
    ], 4.5, 10)
    notes(d, ["Параметры окна: fs=800 Гц, N=2048, T=2,56 с, Δf=0,390625 Гц.",
              "10–200 Гц — выбранная полоса анализа; 200–300 Гц — исследовательская.",
              "400 Гц — Найквист, не граница ровного измерения.",])
    result.append(d)

    d = Drawing()
    d.frame(2, ["Методы обработки.", "Варианты передачи"])
    heading(d, "ТРИ ИССЛЕДУЕМЫЕ СТРАТЕГИИ", "Общий поток измерений; различается место обучения и инференса")
    variants = [
        ("А", "Непрерывный исходный ряд → сервер", "Серверная обработка и расчёт"),
        ("Б", "Временная передача XYZ", "Обучение на сервере → коэффициенты на ESP → локальный расчёт"),
        ("В", "Предварительная формула / модель", "Расчёт на ESP без серверного обучения; передаётся результат"),
    ]
    for i, (tag, name, desc) in enumerate(variants):
        y = 44+i*31
        d.box(29, y, 17, 24, [tag], 7)
        d.text(53, y+9, name, 4.6)
        d.text(53, y+19, desc, 3.7)
    d.rect(236, 44, 166, 114)
    d.lines(244, 55, ["Общий математический контур", "среднее удаляется по каждой оси",
                      "Hann → спектр и полосовые признаки",
                      "RMS / формула и метрика отклонения",
                      "Сравниваются правила и размещение",
                      "вычислений на одних окнах.",
                      "Результаты — после измерений;",
                      "числа качества не подставлять."], 4.3, 13)
    d.image(29, 157, 188, 67, ASSETS / "three-strategies.svg")
    d.text(29, 235, "Рисунок — Три стратегии: маршруты передачи и вычислений", 3.5)
    notes(d, ["А: исходный ряд → серверный DSP/инференс.",
              "Б: временная передача XYZ → обучение на сервере → коэффициенты на ESP → локальный расчёт.",
              "В: заданная формула на ESP без обучения на сервере → только результат.",
              "Б/В — расчётные варианты, не внедрены в полевую прошивку."])
    result.append(d)

    d = Drawing()
    d.frame(3, ["Архитектура.", "Реализация узла"])
    heading(d, "ФИЗИЧЕСКАЯ СХЕМА И МАТЕМАТИЧЕСКИЙ КОНТУР", "Сплошное — имеющиеся соединения; пунктир — интеграция, которую предстоит проверить")
    d.box(28, 47, 61, 28, ["ADXL345", "XYZ · 800 Гц"], 4.5)
    d.box(108, 47, 70, 28, ["ESP32-S3", "датчик · MAC ...94:B4"], 4.1)
    d.box(196, 47, 76, 28, ["ESP32-S3", "приёмник · MAC ...84:68"], 3.9)
    d.box(303, 47, 99, 28, ["Raspberry Pi", "192.168.1.20:8765"], 4.1)
    d.line(89, 61, 108, 61, arrow=True)
    d.parts.append('<path d="M178 61H196" class="thin" stroke-dasharray="2 1" marker-end="url(#arrow)"/>')
    d.parts.append('<path d="M272 61H303" class="thin" stroke-dasharray="2 1" marker-end="url(#arrow)"/>')
    d.text(187, 53, "ESP-NOW · проверка", 3.1, "middle")
    d.text(287, 53, "USB", 3, "middle")
    d.text(344, 82, "Ethernet → сайт (health доступен; интеграция не испытана)", 3.3, "middle")
    d.image(29, 86, 373, 82, ASSETS / "math-pipeline.svg")
    d.text(29, 173, "А / Б / В: одинаковые исходные окна; различается обработка и обучение.", 4.2)
    d.image(29, 182, 56, 53, ASSETS / "sensor-top.jpg")
    d.image(90, 182, 56, 53, ASSETS / "sensor-bottom.jpg")
    d.text(87, 241, "Реальная сборка", 3.2, "middle")
    d.lines(170, 187, [
        "Обе ESP на исправленной прошивке;",
        "пара зашифрована, TX/RX запущены.",
        "USB-приём на Mac: 180,024 с;",
        "архив: 4 508 кадров, 144 256 XYZ.",
        "Pi health доступен по Ethernet.",
        "Прямой USB и сайт не интегрированы.",
    ], 4, 8)
    notes(d, ["Полные MAC: датчик 14:C1:9F:42:94:B4; приёмник 14:C1:9F:41:84:68.",
              "Схема показывает проектируемый end-to-end маршрут; пунктирные участки не подтверждены.",
              "Фото монтажа не являются свидетельством работоспособности."])
    result.append(d)

    d = Drawing()
    d.frame(4, ["Схема эксперимента.", "Методика сравнения"])
    heading(d, "МЕТОДИКА СРАВНЕНИЯ МОДЕЛЕЙ", "План измерений; стендовые результаты пока не заявляются")
    d.box(28, 48, 81, 31, ["Объект", "режим и условия"], 4.5)
    d.box(132, 48, 91, 31, ["ADXL345 + ESP32", "единый ряд и метки"], 4.5)
    d.box(267, 48, 135, 31, ["Опорная запись", "XYZ + время + состояние"], 4.5)
    d.line(109, 63, 132, 63, arrow=True)
    d.line(223, 63, 267, 63, arrow=True)
    d.path("M176 79V104H77V119", arrow=True)
    d.path("M176 104H293V119", arrow=True)
    d.box(29, 119, 112, 31, ["А — исходный ряд → сервер", "серверная модель"], 4.3)
    d.box(151, 119, 112, 31, ["Б — серверное обучение", "коэффициенты → ESP"], 4.2)
    d.box(273, 119, 129, 31, ["В — формула на ESP", "результат без обучения"], 4.2)
    d.text(29, 161, "Порядки вращения — расчёт; крепление и SDOF — схемы, не эксперимент", 4.1)
    d.image(29, 165, 180, 77, ASSETS / "motor-orders.svg")
    d.image(218, 165, 184, 77, ASSETS / "mechanical-model.svg")
    notes(d, ["Уровни отдельно: сбор → передача → запись → вывод.",
              "Сохранять версию формулы, модели и конфигурации.",
              "Численные результаты появятся только после измерений."])
    result.append(d)

    d = Drawing()
    d.frame(5, ["Результаты.", "Выводы и ограничения"])
    heading(d, "МОДЕЛИРОВАНИЕ И ФИЗИЧЕСКАЯ ЗАПИСЬ", "Расчётный пример и настольное измерение ADXL345 показаны раздельно")
    d.rect(29, 45, 373, 75)
    d.line(29, 60, 402, 60)
    d.line(29, 80, 402, 80)
    d.line(29, 100, 402, 100)
    for x in (88, 183, 299):
        d.line(x, 45, x, 120)
    for x, text in ((33, "Параметр"), (92, "Задано"), (187, "Расчёт"), (303, "Граница вывода")):
        d.text(x, 55, text, 4)
    rows = [
        (68, ["Частота", "fs = 800 Гц", "N = 2048; T = 2,56 с", "номинальная"]),
        (88, ["FFT bin", "Δf = fs/N", "0,390625 Гц", "расчётная сетка"]),
        (108, ["Полоса", "10–200 Гц", "200–300 исслед.", "400 Гц — Найквист"]),
    ]
    for y, texts in rows:
        for x, text in zip((33, 92, 187, 303), texts):
            d.text(x, y, text, 3.6)
    d.text(29, 137, "Математический кандидат: median/MAD score; порог не выбран", 4.5)
    d.text(29, 149, "СИНТЕТИЧЕСКИЙ ПРИМЕР", 3.3)
    d.text(218, 149, "РЕАЛЬНАЯ НАСТОЛЬНАЯ ЗАПИСЬ ADXL345 · НЕ МОТОР", 3.3)
    d.image(29, 154, 180, 80, ASSETS / "model-score.svg")
    d.image(218, 154, 184, 80, ASSETS / "bench-signal.svg")
    notes(d, ["Повторный архив: seq 703–5210, нет пропусков последовательности/отсчётов и ошибок FIFO; все CRC валидны.",
              "Найдена одна некорректная serial-строка, не сохранённая в SQLite; старый 60-с capture имел USB-дырку 3 кадра.",
              "График: первые 400/2048 отсчётов чистого окна seq 703–766 (0,5 с), номинальные 800 Гц.",
              "Pi health доступен по Ethernet; прямой USB и сайт не интегрированы."])
    result.append(d)

    paths = []
    for i, drawing in enumerate(result, 1):
        path = HERE / f"sheet-{i:02d}.svg"
        drawing.save(path)
        paths.append(path)
    html = ['<!doctype html><html lang="ru"><meta charset="utf-8">',
            '<title>НИР — пять листов А3</title><style>',
            '@page{size:A3 landscape;margin:0}body{margin:0;background:#ddd}',
            '.sheet{width:420mm;height:297mm;break-after:page;background:white}',
            '.sheet:last-child{break-after:auto}svg{display:block;width:420mm;height:297mm}',
            '@media screen{.sheet{margin:12px auto;box-shadow:0 1px 8px #777}}',
            '</style><body>']
    for path in paths:
        html.append('<section class="sheet">' + path.read_text() + '</section>')
    (HERE / "sheets.html").write_text("\n".join(html) + "</body></html>", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--circuit", action="store_true",
        help="also regenerate the separate sensor wiring drawing",
    )
    args = parser.parse_args()
    architecture()
    strategy_figure()
    math_pipeline_figure()
    sheets()
    if args.circuit:
        circuit()
    print("Built architecture, math figures, and five A3 SVG sheets." +
          (" Circuit drawing regenerated." if args.circuit else " Circuit drawing preserved."))

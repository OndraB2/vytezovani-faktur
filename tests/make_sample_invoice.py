"""Generate a fictional Czech sample invoice as PDF (text layer) and PNG (scan-like).

Usage: python tests/make_sample_invoice.py [output_dir]
"""

import sys
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
]

ITEMS = [
    ("Konzultace – návrh architektury", 8, 1500.00),
    ("Licence software (roční)", 1, 12000.00),
    ("Školení uživatelů", 2, 2500.00),
]
VAT = 0.21


def _font() -> str:
    for p in FONT_CANDIDATES:
        if Path(p).is_file():
            pdfmetrics.registerFont(TTFont("DejaVu", p))
            return "DejaVu"
    return "Helvetica"


def fmt(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",")


def build_pdf(path: Path) -> None:
    font = _font()
    ss = getSampleStyleSheet()
    for s in ss.byName.values():
        s.fontName = font
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm)

    subtotal = sum(q * p for _, q, p in ITEMS)
    total = round(subtotal * (1 + VAT), 2)

    parties = Table(
        [
            [Paragraph("<b>Dodavatel</b>", ss["Normal"]), Paragraph("<b>Odběratel</b>", ss["Normal"])],
            [Paragraph("Ukázková Firma s.r.o.<br/>Vymyšlená 123, 110 00 Praha 1<br/>"
                       "IČO: 12345679<br/>DIČ: CZ12345679", ss["Normal"]),
             Paragraph("Testovací Odběratel a.s.<br/>Smyšlená 45, 602 00 Brno<br/>"
                       "IČO: 00000019<br/>DIČ: CZ00000019", ss["Normal"])],
        ],
        colWidths=[87 * mm, 87 * mm],
    )
    meta = Table(
        [
            ["Číslo faktury:", "FV-2025-0042"],
            ["Datum vystavení:", "3. 3. 2025"],
            ["Datum splatnosti:", "17. 3. 2025"],
            ["Variabilní symbol:", "20250042"],
            ["Forma úhrady:", "převodem"],
        ],
        colWidths=[45 * mm, 60 * mm],
    )
    meta.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), font)]))

    rows = [["Položka", "Počet", "Cena/ks", "Celkem bez DPH"]]
    rows += [[n, str(q), fmt(p), fmt(q * p)] for n, q, p in ITEMS]
    items = Table(rows, colWidths=[85 * mm, 20 * mm, 30 * mm, 39 * mm])
    items.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8ecf3")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
    ]))

    sums = Table(
        [
            ["Základ DPH 21 %:", f"{fmt(subtotal)} Kč"],
            ["DPH 21 %:", f"{fmt(total - subtotal)} Kč"],
            ["Celkem k úhradě:", f"{fmt(total)} Kč"],
        ],
        colWidths=[50 * mm, 45 * mm],
        hAlign="RIGHT",
    )
    sums.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTSIZE", (0, 2), (-1, 2), 12),
        ("LINEABOVE", (0, 2), (-1, 2), 0.8, colors.black),
    ]))

    doc.build([
        Paragraph("FAKTURA – DAŇOVÝ DOKLAD", ss["Title"]),
        parties, Spacer(1, 8 * mm),
        meta, Spacer(1, 8 * mm),
        items, Spacer(1, 6 * mm),
        sums,
    ])


def render_png(pdf: Path, png: Path) -> None:
    import pypdfium2 as pdfium

    page = pdfium.PdfDocument(str(pdf))[0]
    page.render(scale=2).to_pil().convert("L").save(png)


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "tests/fixtures")
    out.mkdir(parents=True, exist_ok=True)
    pdf = out / "sample_invoice.pdf"
    build_pdf(pdf)
    render_png(pdf, out / "sample_invoice.png")
    print(f"Written {pdf} and {out / 'sample_invoice.png'}")

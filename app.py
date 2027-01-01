"""PDF tools website: add a link to every page, insert a PDF, or add a watermark.

Run:  python app.py   then open http://127.0.0.1:5000
"""

import html
import io
import os
import secrets
from datetime import date
from urllib.parse import urlparse

import pymupdf
from flask import Flask, render_template, request, send_file

# Password needed to edit the output. Set it in the OWNER_PASS environment variable.
# Without it, a random one is used and nobody can unlock the output.
OWNER_PASS = os.environ.get("OWNER_PASS") or secrets.token_urlsafe(24)
MAX_MB = 50

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_MB * 1024 * 1024

# Output settings that block editing but open without a password.
PROTECTION = dict(
    encryption=pymupdf.PDF_ENCRYPT_AES_256,
    owner_pw=OWNER_PASS,
    user_pw="",
    permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_COPY | pymupdf.PDF_PERM_ACCESSIBILITY,
)


@app.context_processor
def current_year():
    return {"year": date.today().year}


def page_range(doc, first, last):
    """Return the chosen pages. Numbers start at 1; None means the start or end of the PDF."""
    first = 1 if first is None else first
    last = doc.page_count if last is None else last
    if not 1 <= first <= last <= doc.page_count:
        raise ValueError(f"Choose pages from 1 to {doc.page_count}. 'From' cannot be after 'To'.")
    return doc.pages(first - 1, last)


def form_pages():
    """Read the optional From and To page boxes."""
    try:
        return [
            int(value) if value.strip() else None
            for value in (request.form.get("first", ""), request.form.get("last", ""))
        ]
    except ValueError:
        raise ValueError("Enter whole page numbers.") from None


def add_link(pdf_bytes: bytes, url: str, first: int = None, last: int = None) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ValueError("This PDF is password protected. Upload an unlocked copy.")

        for page in page_range(doc, first, last):
            # Add the link with rotation off, so it covers rotated and cropped pages fully.
            rotation = page.rotation
            page.set_rotation(0)
            page.insert_link({"kind": pymupdf.LINK_URI, "from": page.rect, "uri": url})
            page.set_rotation(rotation)
            # Lock the links (page.annots() does not include them).
            # Do not add the read-only flag: some phone viewers then ignore taps.
            flags = pymupdf.PDF_ANNOT_IS_PRINT | pymupdf.PDF_ANNOT_IS_LOCKED
            for xref, kind, _ in page.annot_xrefs():
                if kind == pymupdf.PDF_ANNOT_LINK:
                    doc.xref_set_key(xref, "F", str(flags))

        return doc.tobytes(**PROTECTION)


def insert_pdf(main_bytes: bytes, extra_bytes: bytes, after_page: int) -> bytes:
    """Return the main PDF with the extra PDF inserted after the given page (0 = start)."""
    with pymupdf.open(stream=main_bytes, filetype="pdf") as doc, pymupdf.open(
        stream=extra_bytes, filetype="pdf"
    ) as extra:
        if doc.needs_pass or extra.needs_pass:
            raise ValueError("A PDF is password protected. Upload unlocked copies.")
        if not 0 <= after_page <= doc.page_count:
            raise ValueError(f"Page number must be from 0 to {doc.page_count} for this PDF.")

        # Merging drops protection, so re-apply it if either file had it.
        protected = doc.metadata["encryption"] or extra.metadata["encryption"]
        doc.insert_pdf(extra, start_at=after_page)
        return doc.tobytes(garbage=3, deflate=True, **(PROTECTION if protected else {}))


def fade_image(image: bytes, opacity: float) -> pymupdf.Pixmap:
    """Return the image as a see-through picture, keeping its own transparent parts."""
    pix = pymupdf.Pixmap(image)
    if pix.colorspace and pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if not pix.alpha:
        pix = pymupdf.Pixmap(pix, 1)
    pix.set_alpha(bytes(int(a * opacity) for a in pix.samples[pix.n - 1 :: pix.n]))
    return pix


def add_watermark(
    pdf_bytes: bytes, text: str = "", logo: bytes = b"", first: int = None, last: int = None,
    transparency: int = 70,
) -> bytes:
    """Return the PDF with a faded text (diagonal) or logo (centred) on pages first to last.

    Page numbers start at 1. A missing first or last means the start or end of the PDF.
    Transparency is a percentage: 0 is solid, higher is more see-through.
    """
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc, pymupdf.open() as stamp:
        if doc.needs_pass:
            raise ValueError("This PDF is password protected. Upload an unlocked copy.")
        pages = page_range(doc, first, last)

        if text:
            # htmlbox handles any language, such as Marathi or Hindi.
            stamp.new_page(width=600, height=110).insert_htmlbox(
                pymupdf.Rect(0, 0, 600, 110),
                f"<p>{html.escape(text)}</p>",
                css="p {font-family: sans-serif; font-size: 70px; color: #808080;"
                " text-align: center; margin: 0;}",
                opacity=1 - transparency / 100,
            )
        else:
            picture = fade_image(logo, 1 - transparency / 100)

        # Saving drops protection, so re-apply it if the document had it.
        protected = doc.metadata["encryption"]
        image_xref = 0
        for page in pages:
            # Work in the visible page, then draw with rotation off so that
            # rotated and cropped pages are placed correctly.
            rotation = page.rotation
            width, height = page.rect.width, page.rect.height
            edge = 0.1 if text else 0.25
            area = page.rect + (width * edge, height * edge, -width * edge, -height * edge)
            area = area * page.derotation_matrix
            page.set_rotation(0)
            if text:
                page.show_pdf_page(area, stamp, 0, rotate=rotation + 45)
            else:
                # Reusing the xref stores the logo only once in the file.
                image_xref = page.insert_image(
                    area,
                    pixmap=None if image_xref else picture,
                    xref=image_xref,
                    rotate=rotation,
                )
            page.set_rotation(rotation)
        return doc.tobytes(garbage=3, deflate=True, **(PROTECTION if protected else {}))


def download(data: bytes, filename: str):
    # Download keeps the original file name.
    name = os.path.basename(filename.replace("\\", "/"))
    return send_file(
        io.BytesIO(data), mimetype="application/pdf", as_attachment=True, download_name=name
    )


def show_insert(error=None, page="", status=200):
    return render_template("insert_page.html", error=error, page=page, max_mb=MAX_MB), status


def show(error=None, link="", status=200):
    return render_template(
        "all_pages.html",
        error=error,
        link=link,
        first=request.form.get("first", "") if status != 413 else "",
        last=request.form.get("last", "") if status != 413 else "",
        max_mb=MAX_MB,
    ), status


@app.get("/")
def home():
    return render_template("home.html")


@app.get("/sw.js")
def service_worker():
    # Served from the root so it can cover every page of the site.
    return app.send_static_file("sw.js")


@app.get("/about")
def about():
    return render_template("about.html")


@app.get("/all-pages")
def all_pages():
    return show()


@app.post("/all-pages")
def process():
    upload = request.files.get("document")
    link = request.form.get("link", "").strip()

    if not upload or not upload.filename:
        return show("Choose a PDF file.", link, 400)
    parsed = urlparse(link)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return show("Enter a full link starting with http:// or https://", link, 400)

    data = upload.read()
    if not data.startswith(b"%PDF"):
        return show("That file is not a PDF.", link, 400)

    try:
        result = add_link(data, link, *form_pages())
    except ValueError as e:
        return show(str(e), link, 400)
    except Exception:
        app.logger.exception("PDF processing failed")
        return show("Could not process this PDF. It may be damaged.", link, 400)

    return download(result, upload.filename)


@app.get("/specific-page")
def insert_page():
    return show_insert()


@app.post("/specific-page")
def process_insert():
    main = request.files.get("document")
    extra = request.files.get("insert")
    page = request.form.get("page", "").strip()

    if not main or not main.filename or not extra or not extra.filename:
        return show_insert("Choose both PDF files.", page, 400)
    try:
        after_page = int(page)
    except ValueError:
        return show_insert("Enter a whole page number.", page, 400)

    main_data, extra_data = main.read(), extra.read()
    if not (main_data.startswith(b"%PDF") and extra_data.startswith(b"%PDF")):
        return show_insert("Both files must be PDFs.", page, 400)

    try:
        result = insert_pdf(main_data, extra_data, after_page)
    except ValueError as e:
        return show_insert(str(e), page, 400)
    except Exception:
        app.logger.exception("PDF insert failed")
        return show_insert("Could not process these PDFs. One may be damaged.", page, 400)

    return download(result, main.filename)


def show_watermark(error=None, text="", status=200):
    return render_template(
        "watermark.html",
        error=error,
        text=text,
        first=request.form.get("first", "") if status != 413 else "",
        last=request.form.get("last", "") if status != 413 else "",
        transparency=request.form.get("transparency", "70") if status != 413 else "70",
        max_mb=MAX_MB,
    ), status


@app.get("/watermark")
def watermark():
    return show_watermark()


@app.post("/watermark")
def process_watermark():
    main = request.files.get("document")
    logo = request.files.get("logo")
    text = request.form.get("text", "").strip()

    if not main or not main.filename:
        return show_watermark("Choose a PDF file.", text, 400)
    has_logo = bool(logo and logo.filename)
    if bool(text) == has_logo:
        return show_watermark("Type a watermark text or choose a logo (only one).", text, 400)
    if len(text) > 100:
        return show_watermark("The text can be up to 100 characters.", text, 400)

    try:
        first, last = form_pages()
    except ValueError as e:
        return show_watermark(str(e), text, 400)

    transparency = request.form.get("transparency", 70, type=int)
    if not 0 <= transparency <= 99:
        return show_watermark("Transparency must be from 0 to 99.", text, 400)

    data = main.read()
    if not data.startswith(b"%PDF"):
        return show_watermark("That file is not a PDF.", text, 400)
    logo_data = logo.read() if has_logo else b""
    if has_logo and not logo_data.startswith((b"\x89PNG", b"\xff\xd8\xff")):
        return show_watermark("The logo must be a PNG or JPG image.", text, 400)

    try:
        result = add_watermark(data, text, logo_data, first, last, transparency)
    except ValueError as e:
        return show_watermark(str(e), text, 400)
    except Exception:
        app.logger.exception("PDF watermark failed")
        return show_watermark("Could not process these files. One may be damaged.", text, 400)

    return download(result, main.filename)


@app.errorhandler(413)
def too_large(_):
    message = f"Upload is too large. The limit is {MAX_MB} MB in total."
    views = {"/specific-page": show_insert, "/watermark": show_watermark}
    return views.get(request.path, show)(message, status=413)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)

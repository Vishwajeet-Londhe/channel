"""PDF tools website: add a link to every page, insert a PDF, or add a watermark.

Run:  python app.py   then open http://127.0.0.1:5000
"""

import html
import io
import os
from datetime import date
from urllib.parse import urlparse
from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf
from flask import Flask, render_template, request, send_file
from werkzeug.urls import iri_to_uri

MAX_MB = 50

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_MB * 1024 * 1024


@app.context_processor
def current_year():
    return {"year": date.today().year}


def page_numbers(doc, first, last):
    """Convert the form's inclusive page numbers to zero-based indices."""
    first = 1 if first is None else first
    last = doc.page_count if last is None else last
    if not 1 <= first <= last <= doc.page_count:
        raise ValueError(f"Choose pages from 1 to {doc.page_count}. 'From' cannot be after 'To'.")
    return range(first - 1, last)


def page_range(doc, first, last):
    numbers = page_numbers(doc, first, last)
    return doc.pages(numbers.start, numbers.stop)


def form_pages():
    """Read the optional From and To page boxes."""
    try:
        return [
            int(value) if value.strip() else None
            for value in (request.form.get("first", ""), request.form.get("last", ""))
        ]
    except ValueError:
        raise ValueError("Enter whole page numbers.") from None


def add_web_link(page, area, uri):
    """Create a borderless URI annotation without changing links already in the PDF."""
    existing = {xref for xref, _, _ in page.annot_xrefs()}
    # insert_link interpolates the URI into PDF syntax. Set it separately so a
    # parenthesis or a literal "/Link" in the address cannot corrupt the action.
    page.insert_link({"kind": pymupdf.LINK_URI, "from": area, "uri": ""})
    (xref,) = (
        ref for ref, kind, _ in page.annot_xrefs()
        if kind == pymupdf.PDF_ANNOT_LINK and ref not in existing
    )
    doc = page.parent
    doc.xref_set_key(xref, "Type", "/Annot")
    doc.xref_set_key(xref, "Border", "[0 0 0]")
    address = pymupdf.get_pdf_str(uri)
    doc.xref_set_key(xref, "A/URI", address)
    doc.xref_set_key(xref, "Contents", address)


def append_link_footer(page, uri):
    """Add a tappable address and return the content area with page rotation off."""
    body, rotation = page.rect, page.rotation
    # Courier is fixed width. Keep the address on one line when possible.
    available = body.width * 0.94
    char_width = pymupdf.get_text_length("M", fontname="cour", fontsize=1)
    columns = int(available / (9 * char_width))
    if columns < 1:
        raise ValueError("This page is too narrow to show the address.")
    lines = [uri[i:i + columns] for i in range(0, len(uri), columns)]
    size = min(14, available / (len(lines[0]) * char_width))
    height = 16 + 1.35 * size * len(lines)
    footer = pymupdf.Rect(0, body.height, body.width, body.height + height)

    # Expand only the bottom edge in the displayed orientation. Set the boxes
    # directly because set_mediabox would also reset the PDF's print boxes.
    expanded = (body | footer) * page.derotation_matrix
    page.set_rotation(0)
    crop = expanded * ~page.transformation_matrix
    doc = page.parent
    for key, rect in (("MediaBox", page.mediabox | crop), ("CropBox", crop)):
        doc.xref_set_key(page.xref, key, "[" + " ".join(f"{v:.6f}" for v in rect) + "]")
    page.set_rotation(rotation)
    unrotate = page.derotation_matrix
    page.set_rotation(0)
    strip = footer * unrotate
    page.draw_rect(strip, color=None, fill=(0.94, 0.96, 1))
    remaining = page.insert_textbox(
        (footer + (0, 8, 0, 0)) * unrotate, lines, fontname="cour", fontsize=size,
        color=(0.08, 0.24, 0.68), align=pymupdf.TEXT_ALIGN_CENTER, rotate=rotation,
        lineheight=1.25,
    )
    if remaining < 0:
        raise ValueError("The address does not fit. Try a shorter link or hide the address.")
    add_web_link(page, strip, uri)
    return body * unrotate


def add_link(
    pdf_bytes: bytes, url: str, first: int = None, last: int = None, *, show_url: bool = False,
) -> bytes:
    uri = iri_to_uri(url)
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ValueError("This PDF is password protected. Upload an unlocked copy.")

        for page in page_range(doc, first, last):
            rotation = page.rotation
            # Use native PDF units for both text and links on scaled pages.
            unit = None
            if show_url:
                unit_type, value = doc.xref_get_key(page.xref, "UserUnit")
                if unit_type != "null":
                    unit = value
                    doc.xref_set_key(page.xref, "UserUnit", "1")
                area = append_link_footer(page, uri)
            else:
                page.set_rotation(0)
                area = page.rect
            # Smaller link areas together cover the entire page.
            for row in pymupdf.make_table(area, cols=3, rows=5):
                for cell in row:
                    add_web_link(page, cell, uri)
            page.set_rotation(rotation)
            if unit is not None:
                doc.xref_set_key(page.xref, "UserUnit", unit)

        return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_NONE)


def insert_pdf(main_bytes: bytes, extra_bytes: bytes, after_page: int) -> bytes:
    """Return the main PDF with the extra PDF inserted after the given page (0 = start)."""
    with pymupdf.open(stream=main_bytes, filetype="pdf") as doc, pymupdf.open(
        stream=extra_bytes, filetype="pdf"
    ) as extra:
        if doc.needs_pass or extra.needs_pass:
            raise ValueError("A PDF is password protected. Upload unlocked copies.")
        if not 0 <= after_page <= doc.page_count:
            raise ValueError(f"Page number must be from 0 to {doc.page_count} for this PDF.")

        doc.insert_pdf(extra, start_at=after_page)
        return doc.tobytes(garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_NONE)


def merge_pdfs(documents) -> bytes:
    """Return all the PDFs joined into one, in the order given."""
    with pymupdf.open() as merged:
        for data in documents:
            with pymupdf.open(stream=data, filetype="pdf") as doc:
                if doc.needs_pass:
                    raise ValueError("A PDF is password protected. Upload unlocked copies.")
                merged.insert_pdf(doc)
        return merged.tobytes(garbage=3, deflate=True)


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
        return doc.tobytes(garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_NONE)


def download(data: bytes, filename: str):
    # Download keeps the original file name.
    name = os.path.basename(filename.replace("\\", "/"))
    return send_file(
        io.BytesIO(data), mimetype="application/pdf", as_attachment=True, download_name=name
    )


def download_zip(results, filename):
    archive = io.BytesIO()
    used_names = set()
    with ZipFile(archive, "w", ZIP_DEFLATED) as zipped:
        for name, result in results:
            base, extension = os.path.splitext(name)
            archive_name = name
            suffix = 2
            while archive_name.casefold() in used_names:
                archive_name = f"{base} ({suffix}){extension}"
                suffix += 1
            used_names.add(archive_name.casefold())
            zipped.writestr(archive_name, result)
    archive.seek(0)
    return send_file(
        archive, mimetype="application/zip", as_attachment=True, download_name=filename
    )


def show_insert(error=None, page="", status=200):
    return render_template(
        "insert_page.html",
        error=error,
        page=page,
        merge=status != 413 and request.form.get("merge") == "1",
        max_mb=MAX_MB,
    ), status


def show(error=None, link="", status=200):
    return render_template(
        "all_pages.html",
        error=error,
        link=link,
        show_url=status != 413 and request.form.get("show_url") == "1",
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
    uploads = [
        upload for upload in request.files.getlist("document")
        if upload and upload.filename
    ]
    link = request.form.get("link", "").strip()

    if not uploads:
        return show("Choose at least one PDF file.", link, 400)
    try:
        parsed = urlparse(link)
        valid = parsed.scheme in ("http", "https") and parsed.hostname
    except ValueError:
        valid = False
    if not valid:
        return show("Enter a full link starting with http:// or https://", link, 400)

    documents = [(upload, upload.read()) for upload in uploads]
    if any(not data.startswith(b"%PDF") for _, data in documents):
        return show("Every selected file must be a PDF.", link, 400)

    try:
        first, last = form_pages()
        results = []
        for upload, data in documents:
            result = add_link(
                data, link, first, last, show_url=request.form.get("show_url") == "1"
            )
            name = os.path.basename(upload.filename.replace("\\", "/"))
            results.append((name, result))
    except ValueError as e:
        return show(str(e), link, 400)
    except Exception:
        app.logger.exception("PDF processing failed")
        return show("Could not process the selected PDFs. One may be damaged.", link, 400)

    if len(results) == 1:
        name, result = results[0]
        return download(result, name)

    return download_zip(results, "linked_documents.zip")


@app.get("/specific-page")
def insert_page():
    return show_insert()


@app.post("/specific-page")
def process_insert():
    mains = [
        upload for upload in request.files.getlist("document")
        if upload and upload.filename
    ]
    extra = request.files.get("insert")
    page = request.form.get("page", "").strip()

    if not mains or not extra or not extra.filename:
        return show_insert("Choose at least one main PDF and the PDF to insert.", page, 400)
    try:
        after_page = int(page)
    except ValueError:
        return show_insert("Enter a whole page number.", page, 400)

    documents = [(upload, upload.read()) for upload in mains]
    extra_data = extra.read()
    if not extra_data.startswith(b"%PDF") or any(
        not data.startswith(b"%PDF") for _, data in documents
    ):
        return show_insert("Every selected file must be a PDF.", page, 400)

    merge = request.form.get("merge") == "1" and len(documents) > 1
    try:
        if merge:
            # The extra PDF goes into the first file only, then the rest follow it.
            first_file = insert_pdf(documents[0][1], extra_data, after_page)
            merged = merge_pdfs([first_file] + [data for _, data in documents[1:]])
            results = [("merged.pdf", merged)]
        else:
            results = [
                (
                    os.path.basename(upload.filename.replace("\\", "/")),
                    insert_pdf(data, extra_data, after_page),
                )
                for upload, data in documents
            ]
    except ValueError as e:
        return show_insert(str(e), page, 400)
    except Exception:
        app.logger.exception("PDF insert failed")
        return show_insert("Could not process the selected PDFs. One may be damaged.", page, 400)

    if len(results) == 1:
        name, result = results[0]
        return download(result, name)
    return download_zip(results, "inserted_pdfs.zip")


def show_watermark(error=None, text="", status=200):
    return render_template(
        "watermark.html",
        error=error,
        text=text,
        merge=status != 413 and request.form.get("merge") == "1",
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
    mains = [
        upload for upload in request.files.getlist("document")
        if upload and upload.filename
    ]
    logo = request.files.get("logo")
    text = request.form.get("text", "").strip()

    if not mains:
        return show_watermark("Choose at least one PDF file.", text, 400)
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

    documents = [(upload, upload.read()) for upload in mains]
    if any(not data.startswith(b"%PDF") for _, data in documents):
        return show_watermark("Every selected file must be a PDF.", text, 400)
    logo_data = logo.read() if has_logo else b""
    if has_logo and not logo_data.startswith((b"\x89PNG", b"\xff\xd8\xff")):
        return show_watermark("The logo must be a PNG or JPG image.", text, 400)

    try:
        results = [
            (
                os.path.basename(upload.filename.replace("\\", "/")),
                add_watermark(data, text, logo_data, first, last, transparency),
            )
            for upload, data in documents
        ]
    except ValueError as e:
        return show_watermark(str(e), text, 400)
    except Exception:
        app.logger.exception("PDF watermark failed")
        return show_watermark("Could not process these files. One may be damaged.", text, 400)

    if len(results) == 1:
        name, result = results[0]
        return download(result, name)
    if request.form.get("merge") == "1":
        return download(merge_pdfs([result for _, result in results]), "merged.pdf")
    return download_zip(results, "watermarked_pdfs.zip")


@app.errorhandler(413)
def too_large(_):
    message = f"Upload is too large. The limit is {MAX_MB} MB in total."
    views = {"/specific-page": show_insert, "/watermark": show_watermark}
    return views.get(request.path, show)(message, status=413)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)

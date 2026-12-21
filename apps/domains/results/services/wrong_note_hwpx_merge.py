"""Combine only renderer-owned wrong-note HWPX files from a completed batch ZIP."""

import hashlib
import io
import re
import shutil
import tempfile
import zipfile
from itertools import count

from hwpx import HwpxDocument
from hwpx.opc.security import (
    MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES, HwpxSecurityError, guard_xml_bytes, guard_zip_file,
)
from lxml import etree
from PIL import Image

from apps.domains.results.services.wrong_note_pdf_service import WrongNotePDFLimitError, WrongNotePDFStaleError

OPF = "{http://www.idpf.org/2007/opf/}"
HH = "{http://www.hancom.co.kr/hwpml/2011/head}"
HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
HS = "{http://www.hancom.co.kr/hwpml/2011/section}"
CONTENT = "Contents/content.hpf"
HEADER = "Contents/header.xml"
PREVIEW = "Preview/PrvText.txt"
MEDIA = re.compile(r"BinData/[\w-]+\.(png|jpg|jpeg)", re.IGNORECASE)
SECTION = re.compile(r"Contents/section[0-9]+\.xml")
LIMIT_MESSAGE = "한글 합본의 크기가 너무 큽니다. 학생 수 또는 차시 범위를 줄여 주세요."


def _xml(package, name):
    data = package.read(name)
    guard_xml_bytes(data)
    root = etree.fromstring(data, parser=etree.XMLParser(
        resolve_entities=False, load_dtd=False, no_network=True, remove_comments=True, remove_pis=True,
    ))
    if root.getroottree().docinfo.doctype:
        raise ValueError("Unexpected document type.")
    return root


def _serialize(root):
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)


def _skeleton(destination):
    # Never copy uploaded metadata, scripts or unrelated files into the combined package.
    with HwpxDocument.new() as empty, zipfile.ZipFile(io.BytesIO(empty.to_bytes())) as blank:
        for name in ("mimetype", "version.xml", "settings.xml", "META-INF/container.xml",
                     "META-INF/manifest.xml", "META-INF/container.rdf", "Preview/PrvImage.png"):
            destination.writestr(name, blank.read(name),
                                 compress_type=zipfile.ZIP_STORED if name == "mimetype" else zipfile.ZIP_DEFLATED)
        content = _xml(blank, CONTENT)
    manifest = content.find(OPF + "manifest")
    spine = content.find(OPF + "spine")
    manifest.remove(manifest.find(OPF + "item[@id='section0']"))
    spine.remove(spine.find(OPF + "itemref[@idref='section0']"))
    etree.SubElement(manifest, OPF + "item", {"id": "version", "href": "../version.xml", "media-type": "application/xml"})
    return content


def _equation_text(node):
    # HWPX stores the formula itself as plain text in hp:equation/hp:script.
    return (node.tag == HP + "script" and node.getparent() is not None
            and node.getparent().tag == HP + "equation" and not node.attrib and not len(node))


class _CombinedDocument:
    def __init__(self, destination):
        self.destination = destination
        self.content = _skeleton(destination)
        self.manifest = self.content.find(OPF + "manifest")
        self.spine = self.content.find(OPF + "spine")
        self.header = None
        self.media = {}
        self.object_ids = count(1)
        self.sections = 0
        self.preview = []
        self.remaining = MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES

    def _add_image(self, package, href):
        return self.add_image_bytes(package.read(href))

    def add_image_bytes(self, data):
        # Problem images and template logos often recur for an entire class.
        digest = hashlib.sha256(data).digest()
        if digest in self.media:
            return self.media[digest][0]
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
            ext = "png" if image.format == "PNG" else "jpg"
            image.verify()
        item_id = f"BIN{len(self.media) + 1:04d}"
        name = f"BinData/{item_id}.{ext}"
        self.destination.writestr(name, data, compress_type=zipfile.ZIP_STORED)
        etree.SubElement(self.manifest, OPF + "item", {
            "id": item_id, "href": name, "media-type": "image/png" if ext == "png" else "image/jpeg", "isEmbeded": "1",
        })
        self.media[digest] = item_id, ext
        return item_id

    def _remap(self, root, images):
        for element in root.iter():
            if (element.tag in {HP + "ole", HP + "video"} or element.get("href")
                    or (element.tag == HP + "script" and not _equation_text(element))):
                raise ValueError("Unsupported embedded object.")
            if "binaryItemIDRef" in element.attrib:
                element.set("binaryItemIDRef", images[element.get("binaryItemIDRef")])
            if element.tag in {HP + "p", HP + "pic", HP + "tbl", HP + "colPr",
                               HP + "rect", HP + "equation"} and element.get("id"):
                new_id = str(next(self.object_ids))
                element.set("id", new_id)
                if "instid" in element.attrib:
                    element.set("instid", new_id)

    def _check_header(self, package, images):
        header = _xml(package, HEADER)
        if header.tag != HH + "head" or header.find(HH + "refList") is None:
            raise ValueError("Missing HWPX header.")
        header.attrib.pop("secCnt", None)
        listing = header.find(f"{HH}refList/{HH}binDataList")
        if listing is not None:
            listing.getparent().remove(listing)
        self._remap(header, images)
        if self.header is None:
            self.header = header
        elif _serialize(header) != _serialize(self.header):
            raise ValueError("Student styles differ.")

    def add_student(self, package):
        guard_zip_file(package)
        self.remaining -= sum(info.file_size for info in package.infolist())
        if self.remaining < 0:
            raise HwpxSecurityError("Class size limit exceeded.")
        names = package.namelist()
        if len(names) != len(set(names)) or package.read("mimetype") != b"application/hwp+zip":
            raise ValueError("Invalid HWPX container.")
        content = _xml(package, CONTENT)
        items = content.findall(f"{OPF}manifest/{OPF}item")
        parts = {item.get("id"): item.get("href", "") for item in items}
        if len(parts) != len(items) or not all(parts):
            raise ValueError("Invalid HWPX manifest.")
        images = {key: self._add_image(package, href) for key, href in parts.items() if MEDIA.fullmatch(href)}
        self._check_header(package, images)
        paths = [parts[ref.get("idref")] for ref in content.findall(f"{OPF}spine/{OPF}itemref")]
        sections = [path for path in paths if SECTION.fullmatch(path)]
        stored_sections = {name for name in names if SECTION.fullmatch(name)}
        if (not sections or set(sections) != stored_sections
                or sections != [f"Contents/section{i}.xml" for i in range(len(sections))]):
            raise ValueError("Missing or unordered student sections.")
        for index, source in enumerate(sections):
            section = _xml(package, source)
            first = section.find(HP + "p")
            if section.tag != HS + "sec" or first is None:
                raise ValueError("Invalid student section.")
            if index == 0 and self.sections:
                first.set("pageBreak", "1")
            self._remap(section, images)
            section_id = f"section{self.sections}"
            name = f"Contents/{section_id}.xml"
            self.destination.writestr(name, _serialize(section))
            etree.SubElement(self.manifest, OPF + "item", {"id": section_id, "href": name, "media-type": "application/xml"})
            etree.SubElement(self.spine, OPF + "itemref", idref=section_id, linear="yes")
            self.sections += 1
        self.preview.append(package.read(PREVIEW).decode("utf-8") if PREVIEW in names else "오답노트")

    def finish(self):
        self.header.set("secCnt", str(self.sections))
        if self.media:
            listing = etree.SubElement(self.header.find(HH + "refList"), HH + "binDataList", itemCnt=str(len(self.media)))
            for index, (item_id, extension) in enumerate(self.media.values()):
                etree.SubElement(listing, HH + "binItem", id=str(index), Type="Embedding",
                                 BinData=f"{item_id}.{extension}", Format=extension)
        self.destination.writestr(HEADER, _serialize(self.header))
        self.destination.writestr(CONTENT, _serialize(self.content))
        self.destination.writestr(PREVIEW, "\n".join(self.preview))
        guard_zip_file(self.destination)


def combine_hwpx(student_zip, destination):
    """Build the sibling file from a private ZIP created by the same worker."""
    try:
        with zipfile.ZipFile(student_zip) as archive, zipfile.ZipFile(
            destination, "w", compression=zipfile.ZIP_DEFLATED,
        ) as output:
            if len(archive.infolist()) < 2:
                raise ValueError("Missing students.")
            document = _CombinedDocument(output)
            for member in archive.infolist():
                # Nested ZipExtFile seeks replay data. Spool one child for bounded memory and linear reads.
                with archive.open(member) as stream, tempfile.TemporaryFile() as child:
                    shutil.copyfileobj(stream, child)
                    with zipfile.ZipFile(child) as package:
                        document.add_student(package)
            document.finish()
    except HwpxSecurityError:
        raise WrongNotePDFLimitError(LIMIT_MESSAGE) from None
    except (KeyError, ValueError, zipfile.BadZipFile, etree.XMLSyntaxError, Image.UnidentifiedImageError):
        raise WrongNotePDFStaleError("학생별 한글 파일을 합칠 수 없습니다. 양식을 확인하고 다시 출력해 주세요.") from None

"""Web Image-PDF output: saves a screenshot (PNG) of the web page at each input record's URL, and optionally one
PDF with a page per screenshot.

Chrome, driven by the visokio-omniprint package, opens each page in a window of the chosen size and saves what it
shows. The output lists the files written.
"""
import os
import re
import sys
import time
import traceback
import unicodedata
from urllib.parse import quote, urlsplit, urlunsplit

import pandas as pd
from omniscope.api import OmniscopeApi
from visokio_omniprint import Image, ImagesPdf

api = OmniscopeApi()

FIELDS = ["URL", "Screenshot path", "Screenshot filename", "PDF"]

# FIXME debug "Unknown status": remove these logs before the pull request
_DEBUG_START = time.time()


def debug(message):
    """A line in the block's log (stdout and stderr, in case only one is shown)."""
    line = f"[WEBIMG-DEBUG +{time.time() - _DEBUG_START:.1f}s] {message}"
    print(line, flush=True)
    print(line, file=sys.stderr, flush=True)


def _debug_excepthook(kind, value, tb):
    debug("UNCAUGHT " + "".join(traceback.format_exception(kind, value, tb)))
    sys.__excepthook__(kind, value, tb)


sys.excepthook = _debug_excepthook
_api_abort = api.abort


def _logged_abort(message=""):
    debug(f"api.abort({message!r})")
    return _api_abort(message)


api.abort = _logged_abort
debug(f"start: python {sys.version.split()[0]}, cwd {os.getcwd()}, pid {os.getpid()}, argv {sys.argv}")
for _name in ("abort", "close", "cancel", "write_output_records", "update_message", "read_input_records"):
    debug(f"api.{_name} exists: {hasattr(api, _name)}")


def text(value):
    """A cell or option value as trimmed text; empty for a missing value."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def with_credentials(url, user, password):
    """The URL with user:password@ before the host (for Basic Authentication); path, query and #part kept."""
    if not user or not password:
        return url
    p = urlsplit(url)
    host = p.netloc.rsplit("@", 1)[-1]
    return urlunsplit((p.scheme, f"{quote(user, safe='')}:{quote(password, safe='')}@{host}", p.path, p.query,
                       p.fragment))


def hide(message, password):
    if password:
        for p in {password, quote(password, safe="")}:
            message = message.replace(p, "***")
    return message


# A file name has to work on Windows, macOS and Linux, wherever the server runs and the files end up
FORBIDDEN_CHARACTERS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')  # Windows' list; covers macOS's ":" and Linux's "/"
# Device names Windows refuses as a file name, in any case and with any extension ("con.png", "Nul.txt.png")
WINDOWS_RESERVED_NAME = re.compile(r"^(con|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3])(\..*)?$",
                                   re.IGNORECASE)
# The longest stem, in UTF-8 bytes: file systems allow 255 bytes in a name (macOS and Linux count UTF-8 bytes); this
# leaves room for "_<n>" from unique() and ".png"
MAX_STEM_BYTES = 200


def png_file_name(name):
    """A screenshot file name from a field value, safe on Windows, macOS and Linux; empty when nothing usable is left.

    Characters a file name can't hold are removed, spaces collapsed, leading and trailing dots and spaces trimmed
    (Windows drops trailing ones; a leading dot hides the file on macOS and Linux), a Windows device name is made
    valid (see below), the name is cut to MAX_STEM_BYTES, and ".png" is added (an existing ".png" in any case becomes
    ".png").

    Windows device names (CON, NUL, COM1, ...) follow the block's usual "<name>_<n>.png" pattern: "con" -> "con_0".
    Windows refuses a device name whatever follows its first dot, so a suffix cannot fix "nul.txt" ("nul.txt_0" is
    still refused); that less likely case gets a "_" in front instead: "nul.txt" -> "_nul.txt".
    """
    if isinstance(name, float) and name.is_integer():
        name = int(name)  # 42, not 42.0, from a number field that has empty values
    name = unicodedata.normalize("NFC", text(name))  # one form for accented letters, as macOS may store either
    name = re.sub(r"\s+", " ", name)  # tabs and line breaks become spaces, before control characters are removed
    name = re.sub(r" {2,}", " ", FORBIDDEN_CHARACTERS.sub("", name)).strip(" .")
    if name.lower().endswith(".png"):
        name = name[:-4].rstrip(" .")
    if not name:
        return ""
    reserved = WINDOWS_RESERVED_NAME.match(name)
    if reserved:
        name = "_" + name if reserved.group(2) else name + "_0"
    name = name.encode("utf-8")[:MAX_STEM_BYTES].decode("utf-8", "ignore").rstrip(" .")  # never splits a character
    return name + ".png"


def unique(name, taken):
    """name, or name_2.png, name_3.png, ... if a screenshot of this run already has it (case-insensitively)."""
    stem, candidate, n = name[:-4], name, 1
    while candidate.lower() in taken:
        n += 1
        candidate = f"{stem}_{n}.png"
    taken.add(candidate.lower())
    return candidate


def screen_size(resolution, orientation):
    """(width, height) in pixels of the screenshots: the resolution, turned on its side for Portrait."""
    width, height = (int(v) for v in str(resolution).lower().split("x"))
    return (height, width) if orientation == "P" else (width, height)


class SizedImage(Image):
    """visokio-omniprint's Image, with the page area of Chrome's window set to the screenshot size. (The package
    always opens a 1920x1080 window, whose page area is smaller still, whatever resolution was chosen.)"""

    def __init__(self, width, height):
        super().__init__()
        self.width, self.height = width, height

    def get_driver(self, is_docker):
        driver = super().get_driver(is_docker)
        driver.set_window_size(self.width, self.height)
        extra_w, extra_h = driver.execute_script(
            "return [window.outerWidth - window.innerWidth, window.outerHeight - window.innerHeight];")
        if extra_w or extra_h:
            driver.set_window_size(self.width + extra_w, self.height + extra_h)
        return driver


url_field = api.get_option("url_field")
folder = text(api.get_option("folder_path"))
resolution = api.get_option("resolution") or "1280x720"
orientation = api.get_option("orientation") or "L"
delay = api.get_option("sleep_seconds")
create_pdf = bool(api.get_option("create_pdf"))
pdf_name = text(api.get_option("pdf_file_name")) or "screenshots.pdf"
compressed = bool(api.get_option("compression"))
tinify = bool(api.get_option("tinify"))
tinify_key = text(api.get_option("tinify_key"))
tinify_width = api.get_option("tinify_width")
user = text(api.get_option("auth_username"))
password = api.get_option("auth_password") or ""

file_name_field = text(api.get_option("file_name_field"))
debug(f"options: url_field={url_field!r} folder={folder!r} resolution={resolution!r} orientation={orientation!r} "
      f"delay={delay!r} create_pdf={create_pdf} pdf_name={pdf_name!r} compressed={compressed} tinify={tinify} "
      f"user set={bool(user)} file_name_field={file_name_field!r}")

data = api.read_input_records(input_number=0)
if data is None:
    debug("input 0: None")
else:
    debug(f"input 0: {len(data)} records, columns {list(data.columns)}, dtypes {dict(data.dtypes.astype(str))}")
    debug(f"input 0 rows: {data.to_dict('records')}")
if data is None:
    api.abort("Connect the records holding the web page URLs.")
if not url_field:
    api.abort("Choose the field holding the web page URLs.")
if url_field not in data.columns:
    api.abort(f"The field {url_field!r} is not in the input. Choose the field holding the web page URLs.")
if file_name_field and file_name_field not in data.columns:
    api.abort(f"The field {file_name_field!r} is not in the input. Choose the field holding the file names, or none.")
if not folder:
    api.abort("Choose the output folder for the screenshots.")
if delay is None:
    delay = 3
if delay < 0:
    api.abort("The page load delay can't be negative.")
if tinify and (not tinify_key or not tinify_width or tinify_width <= 0):
    api.abort("Tinify needs an API key and an image width in pixels (or untick Tinify).")
if not pdf_name.lower().endswith(".pdf"):
    pdf_name += ".pdf"
width, height = screen_size(resolution, orientation)
debug(f"checks passed; screen {width}x{height}, delay {delay}")

try:
    os.makedirs(folder, exist_ok=True)
except OSError as exc:
    api.abort(f"Can't create the output folder {folder}: {exc}")

camera = SizedImage(width, height)
shots = []
skipped = 0
taken = set()  # file names used in this run, lower case
for position, (_, row) in enumerate(data.iterrows()):
    url = text(row[url_field])
    if not url:
        skipped += 1
        continue
    # The record's own file name if there is a field for it; otherwise (or if empty) numbered by record
    file_name = unique((file_name_field and png_file_name(row[file_name_field])) or f"screenshot_{position}.png",
                       taken)
    path = os.path.join(folder, file_name)
    debug(f"record {position}: url={url!r} name value="
          f"{(row[file_name_field] if file_name_field else None)!r} -> {file_name!r}")
    api.update_message(f"Screenshot of {url} ({len(shots) + 1} of {len(data) - skipped})")
    try:
        camera.grab_screenshot_in_path(with_credentials(url, user, password), delay, api.is_docker(), path)
    except Exception as exc:  # noqa: BLE001 - Chrome errors stop the block with a clear message
        api.abort(f"Could not take a screenshot of record {position + 1} ({url}): {hide(str(exc), password)}")
    debug(f"record {position}: written={os.path.exists(path)} size="
          f"{os.path.getsize(path) if os.path.exists(path) else None}")
    shots.append({"URL": url, "Screenshot path": path, "Screenshot filename": file_name, "PDF": ""})

debug(f"screenshots done: {len(shots)} taken, {skipped} skipped")
if create_pdf and shots:
    # The PDF is made from the full-size screenshots: one page per screenshot, the page the size of the screenshot
    pdf_path = os.path.join(folder, pdf_name)
    pages = ImagesPdf()
    for shot in shots:
        pages.add_path(shot["Screenshot path"])
    pages.create_pdf_in_path(pdf_path, orientation, resolution, compressed)
    for shot in shots:
        shot["PDF"] = pdf_path
    debug(f"pdf {pdf_path!r}: written={os.path.exists(pdf_path)}")

if tinify:
    for shot in shots:
        try:
            camera.tinify(tinify_key, shot["Screenshot path"], int(tinify_width))
        except Exception as exc:  # noqa: BLE001 - the Tinify service's errors (bad key, quota) stop the block
            api.abort(f"Tinify could not shrink {shot['Screenshot filename']}: {exc}")

output = pd.DataFrame(shots, columns=FIELDS)
debug(f"writing output 0: {len(output)} records, columns {list(output.columns)}, dtypes "
      f"{dict(output.dtypes.astype(str))}")
try:
    _result = api.write_output_records(output, output_number=0)
    debug(f"write_output_records returned {_result!r}")
except BaseException as _exc:  # FIXME debug
    debug("write_output_records FAILED: " + traceback.format_exc())
    raise
summary = f"{len(shots)} screenshot{'s' if len(shots) != 1 else ''} saved in {folder}"
if create_pdf and shots:
    summary += f", and {pdf_name}"
if skipped:
    summary += f"; {skipped} record{'s' if skipped != 1 else ''} without a URL skipped"
debug(f"closing with summary {summary + '.'!r}")
try:
    _result = api.close(summary + ".")
    debug(f"close returned {_result!r}")
except BaseException as _exc:  # FIXME debug
    debug("close FAILED: " + traceback.format_exc())
    raise
debug("end of script")

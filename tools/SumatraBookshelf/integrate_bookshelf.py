#!/usr/bin/env python3
"""Apply native My Books catalogue support to the pinned SumatraPDF revision."""
from pathlib import Path
import argparse
import subprocess
import sys

REV = "a771059537f93b8a89755aa96dabd3980c04b5c2"

def replace(path: Path, old: str, new: str, label: str) -> None:
    src = path.read_text(encoding="utf-8")
    n = src.count(old)
    if n == 0:
        # Idempotency must test the complete replacement, not substring
        # containment: some intended replacements shorten an existing block.
        # A substring check incorrectly treated those as already applied.
        if src.count(new) == 1:
            return
        raise RuntimeError(f"{label}: expected one anchor in {path}, found 0")
    if n != 1:
        raise RuntimeError(f"{label}: expected one anchor in {path}, found {n}")
    path.write_text(src.replace(old, new, 1), encoding="utf-8", newline="")

def insert(path: Path, anchor: str, block: str, label: str) -> None:
    src = path.read_text(encoding="utf-8")
    lines = block.strip().splitlines()
    if not lines:
        raise ValueError(f"{label}: refusing to insert an empty block")
    # Blocks are authored with a leading newline for readable source layout.
    # splitlines()[0] would therefore be "", which matches every file and
    # silently skipped every insertion (model, table helpers and tab handlers).
    sentinel = lines[0].strip()
    if sentinel in src:
        return
    n = src.count(anchor)
    if n != 1:
        raise RuntimeError(f"{label}: expected one insertion anchor in {path}, found {n}")
    path.write_text(src.replace(anchor, block + "\n" + anchor, 1), encoding="utf-8", newline="")

API = r'''
struct DocController;
struct BookLibraryInfo {
    Str title, author, language, tags, format, lastRead;
    Str publisher, published, description, drm, identifier;
};
void BookLibraryEnsureLoaded();
int BookLibraryCount();
void BookLibraryCollectFiles(Str searchQuery, Vec<FileState*>& files, StrVec& filterWords);
bool BookLibraryGetInfo(Str path, BookLibraryInfo* out);
FileState* BookLibraryFindState(Str path);
void BookLibraryRecordOpened(Str path, DocController* ctrl, MainWindow* win);
'''

MODEL = r'''
// Sumatra Bookshelf: a persistent catalogue independent from Recent Files.
#include <time.h>

struct BookLibraryEntry {
    FileState* fs = nullptr;
    Str title, author, language, tags, format, lastRead;
    Str publisher, published, description, drm, identifier;
};
static Vec<BookLibraryEntry> gBookLibrary;
static bool gBookLibraryLoaded = false;
static i64 gBookLibraryLoadedSize = -2;
static constexpr char kBookLibrarySep = '\x1f';

static TempStr BookLibraryIndexPathTemp() {
    return GetPathInAppDataDirTemp(StrL("SumatraPDF-bookshelf-library.txt"));
}

static TempStr BookLibraryNowTemp() {
    time_t now = time(nullptr);
    struct tm local{};
#if OS_WIN
    localtime_s(&local, &now);
#else
    localtime_r(&now, &local);
#endif
    char buf[64]{};
    strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M", &local);
    return str::DupTemp(Str(buf));
}

static bool BookLibraryTakeField(Str* row, Str* field) {
    int p = str::IndexOfChar(*row, kBookLibrarySep);
    if (p < 0) return false;
    *field = Str(row->s, p);
    *row = Str(row->s + p + 1, row->len - p - 1);
    return true;
}

static void BookLibraryAppendField(str::Builder& out, Str value) {
    for (int i = 0; i < len(value); i++) {
        char ch = value.s[i];
        if (ch == kBookLibrarySep || ch == '\r' || ch == '\n') ch = ' ';
        out.Append(Str(&ch, 1));
    }
    out.Append(Str(&kBookLibrarySep, 1));
}

static int BookLibraryIndexOf(Str path) {
    for (int i = 0; i < len(gBookLibrary); i++) {
        if (gBookLibrary[i].fs && str::EqI(gBookLibrary[i].fs->filePath, path)) return i;
    }
    return -1;
}

static BookLibraryEntry* BookLibraryUpsert(Str path, Str title, Str author, Str language, Str tags,
                                            Str format, Str lastRead, Str publisher, Str published,
                                            Str description, Str drm, Str identifier) {
    if (len(path) == 0) return nullptr;
    int idx = BookLibraryIndexOf(path);
    BookLibraryEntry entry{};
    if (idx >= 0) {
        entry = gBookLibrary[idx];
        VecRemoveAt(gBookLibrary, idx);
    } else {
        entry.fs = NewFileState(path);
    }
    VecInsertAt(gBookLibrary, 0, entry);
    BookLibraryEntry* e = &gBookLibrary[0];
    auto set = [](Str* dst, Str src) {
        if (len(src) > 0) str::ReplaceWithCopy(dst, src);
    };
    set(&e->title, title); set(&e->author, author); set(&e->language, language);
    set(&e->tags, tags); set(&e->format, format); set(&e->lastRead, lastRead);
    set(&e->publisher, publisher); set(&e->published, published);
    set(&e->description, description); set(&e->drm, drm); set(&e->identifier, identifier);
    if (len(e->title) == 0) str::ReplaceWithCopy(&e->title, path::GetBaseNameTemp(path));
    return e;
}

static void BookLibrarySave() {
    TempStr path = BookLibraryIndexPathTemp();
    if (len(path) == 0 || !dir::CreateForFile(path)) return;
    str::Builder out;
    for (int i = len(gBookLibrary) - 1; i >= 0; i--) {
        const BookLibraryEntry& e = gBookLibrary[i];
        if (!e.fs || len(e.fs->filePath) == 0) continue;
        BookLibraryAppendField(out, e.fs->filePath);
        BookLibraryAppendField(out, e.title); BookLibraryAppendField(out, e.author);
        BookLibraryAppendField(out, e.language); BookLibraryAppendField(out, e.tags);
        BookLibraryAppendField(out, e.format); BookLibraryAppendField(out, e.lastRead);
        BookLibraryAppendField(out, e.publisher); BookLibraryAppendField(out, e.published);
        BookLibraryAppendField(out, e.description); BookLibraryAppendField(out, e.drm);
        BookLibraryAppendField(out, e.identifier);
        out.Append(StrL("\n"));
    }
    Str data = out.TakeStr();
    bool ok = file::WriteFileAtomic(path, data);
    AutoFree freeData(data.s);
    if (ok) gBookLibraryLoadedSize = file::GetSize(path);
    HomePageInvalidateLayoutCache();
}

void BookLibraryEnsureLoaded() {
    TempStr path = BookLibraryIndexPathTemp();
    if (len(path) == 0) return;
    i64 size = file::GetSize(path);
    if (gBookLibraryLoaded && size == gBookLibraryLoadedSize) return;
    gBookLibraryLoaded = true;
    gBookLibraryLoadedSize = size;
    if (size <= 0) return;
    Str data = file::ReadFile(path);
    AutoFree freeData(data.s);
    while (len(data) > 0) {
        int end = str::IndexOfChar(data, '\n');
        Str line = end < 0 ? data : Str(data.s, end);
        data = end < 0 ? Str{} : Str(data.s + end + 1, data.len - end - 1);
        if (len(line) == 0) continue;
        Str f[12]{};
        bool valid = true;
        for (int i = 0; i < dimof(f); i++) {
            if (!BookLibraryTakeField(&line, &f[i])) { valid = false; break; }
        }
        if (valid && len(f[0]) > 0)
            BookLibraryUpsert(f[0], f[1], f[2], f[3], f[4], f[5], f[6],
                              f[7], f[8], f[9], f[10], f[11]);
    }
}

int BookLibraryCount() {
    BookLibraryEnsureLoaded();
    return len(gBookLibrary);
}

FileState* BookLibraryFindState(Str path) {
    BookLibraryEnsureLoaded();
    int i = BookLibraryIndexOf(path);
    return i >= 0 ? gBookLibrary[i].fs : nullptr;
}

bool BookLibraryGetInfo(Str path, BookLibraryInfo* out) {
    if (!out) return false;
    *out = {};
    BookLibraryEnsureLoaded();
    int i = BookLibraryIndexOf(path);
    if (i < 0) return false;
    const BookLibraryEntry& e = gBookLibrary[i];
    out->title=e.title; out->author=e.author; out->language=e.language; out->tags=e.tags;
    out->format=e.format; out->lastRead=e.lastRead; out->publisher=e.publisher;
    out->published=e.published; out->description=e.description; out->drm=e.drm;
    out->identifier=e.identifier;
    return true;
}

void BookLibraryCollectFiles(Str query, Vec<FileState*>& files, StrVec& words) {
    BookLibraryEnsureLoaded();
    if (len(query) > 0) SplitFilterToWords(query, words);
    for (const BookLibraryEntry& e : gBookLibrary) {
        if (!e.fs || len(e.fs->filePath) == 0) continue;
        if (len(words) > 0 &&
            !FilterMatches(e.title, words) && !FilterMatches(e.author, words) &&
            !FilterMatches(e.language, words) && !FilterMatches(e.tags, words) &&
            !FilterMatches(e.publisher, words) && !FilterMatches(e.description, words) &&
            !FilterMatches(e.identifier, words) && !FilterMatches(e.fs->filePath, words)) continue;
        VecAppend(files, e.fs);
    }
}

static bool BookLibrarySupported(FileType ft) {
    return IsEbookFileType(ft) || ft == FileType::PDF || ft == FileType::Cbz ||
           ft == FileType::Cbr || ft == FileType::Cb7 || ft == FileType::Cbt ||
           ft == FileType::DjVu || ft == FileType::Xps || ft == FileType::Chm;
}

void BookLibraryRecordOpened(Str path, DocController* ctrl, MainWindow* win) {
    if (!win || len(path) == 0 || !CanAccessDisk() || !HasPermission(Perm::SavePreferences) ||
        gPluginMode || !file::Exists(path) || path::GetType(path) == path::Type::Dir) return;
    FileType ft = GuessFileTypeFromName(path, true);
    if (!BookLibrarySupported(ft)) return;
    TempStr title, author, language, tags, publisher, published, description, drm, identifier;
    if (ctrl) {
        title = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Title));
        author = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Author));
        language = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Language));
        tags = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Keywords));
        publisher = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Publisher));
        published = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::CreationDate));
        description = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Subject));
        drm = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Encryption));
        identifier = str::NormalizeWSTemp(ctrl->GetPropertyTemp(DocProp::Identifier));
    }
    TempStr ext = path::GetExtTemp(path);
    TempStr format = len(ext) > 1 ? str::DupTemp(Str(ext.s + 1, ext.len - 1)) : str::DupTemp(ext);
    str::ToUpperInPlace(format);
    BookLibraryEntry* e = BookLibraryUpsert(path, title, author, language, tags, format,
                                           BookLibraryNowTemp(), publisher, published,
                                           description, drm, identifier);
    if (e && ctrl) e->fs->pageCount = ctrl->PageCount();
    BookLibrarySave();
    if (e) CreateThumbnailForFile(win, e->fs);
    MaybeRedrawHomePage();
}
'''

DRAW = r'''
struct BookLibraryColumnRects {
    Rect cover, title, author, language, tags, format, lastRead, publisher, published, drm, description;
};
static BookLibraryColumnRects BookLibraryColumns(Rect row) {
    BookLibraryColumnRects c{};
    int pad = DpiScale(6), gap = DpiScale(8), x = row.x + pad;
    auto next = [&](Rect* r, int w) { *r = {x, row.y, DpiScale(w), row.dy}; x += r->dx + gap; };
    next(&c.cover,40); next(&c.title,148); next(&c.author,102); next(&c.language,58);
    next(&c.tags,80); next(&c.format,45); next(&c.lastRead,92); next(&c.publisher,92);
    next(&c.published,84); next(&c.drm,58);
    c.description = {x,row.y,std::max(0,row.x+row.dx-pad-x),row.dy};
    if (IsUIRtl()) {
        Rect* cols[] = {&c.cover,&c.title,&c.author,&c.language,&c.tags,&c.format,
                        &c.lastRead,&c.publisher,&c.published,&c.drm,&c.description};
        for (Rect* r : cols) r->x = row.x + row.dx - (r->x-row.x) - r->dx;
    }
    return c;
}
static u32 BookLibraryTextFormat(bool rtl) {
    return gfxTextVCenter | gfxTextEllipsis | (rtl ? gfxTextRight : gfxTextLeft);
}
static void DrawBookLibraryTableHeader(Gfx* gfx, Rect row) {
    if (row.IsEmpty()) return;
    BookLibraryColumnRects c = BookLibraryColumns(row);
    gfx->FillRect(row, ThemeControlBackgroundColor());
    gfx->DrawLine(Rect(row.x,row.y+row.dy-1,row.dx,0), ThemeEdgeColor());
    PlatformFont* font = HomePageFont(11);
    Color col = ThemeWindowDarkerTextColor();
    u32 fmt = BookLibraryTextFormat(IsUIRtl());
    gfx->DrawText(Tr("Title"),c.title,fmt,font,col);
    gfx->DrawText(Tr("Author"),c.author,fmt,font,col);
    gfx->DrawText(Tr("Language"),c.language,fmt,font,col);
    gfx->DrawText(Tr("Tags"),c.tags,fmt,font,col);
    gfx->DrawText(Tr("Format"),c.format,fmt,font,col);
    gfx->DrawText(Tr("Last Read"),c.lastRead,fmt,font,col);
    gfx->DrawText(Tr("Publisher"),c.publisher,fmt,font,col);
    gfx->DrawText(Tr("Published on"),c.published,fmt,font,col);
    gfx->DrawText(Tr("DRM"),c.drm,fmt,font,col);
    gfx->DrawText(Tr("Description"),c.description,fmt,font,col);
}
static void DrawBookLibraryListRow(Gfx* gfx, ThumbnailLayout& thumb, const StrVec& words,
                                   Vec<u8>& highlighted, PlatformFont* font, Color bg, bool rtl,
                                   bool selected) {
    FileState* fs = thumb.fs;
    Rect row = thumb.rcListRow;
    BookLibraryInfo info{};
    BookLibraryGetInfo(fs->filePath, &info);
    if (selected) DrawHomeSelectionOutline(gfx, HomeSelectionOutlineRect(thumb), 4);
    if (gShowListSeparatorLine)
        gfx->DrawLine(Rect(row.x,row.y+row.dy-1,row.dx,0), AccentColor(ThemeMainWindowBackgroundColor(),30));
    BookLibraryColumnRects c = BookLibraryColumns(row);
    Pixmap* cover = LoadThumbnail(fs);
    if (cover) {
        gfx->DrawPixmap(cover, FitRectInRect(Size(cover->width,cover->height),c.cover));
        thumb.szThumb = Size(cover->width,cover->height);
    }
    u32 fmt = BookLibraryTextFormat(rtl);
    TempStr title = len(info.title) > 0 ? str::DupTemp(info.title) : path::GetBaseNameTemp(fs->filePath);
    DrawMaybeHighlightedText(gfx,c.title,title,words,highlighted,bg,rtl,false,fmt,font,ThemeWindowTextColor());
    gfx->DrawText(info.author,c.author,fmt,font,ThemeWindowTextColor());
    gfx->DrawText(info.language,c.language,fmt,font,ThemeWindowDarkerTextColor());
    gfx->DrawText(info.tags,c.tags,fmt,font,ThemeWindowDarkerTextColor());
    gfx->DrawText(info.format,c.format,fmt,font,ThemeWindowTextColor());
    gfx->DrawText(info.lastRead,c.lastRead,fmt,font,ThemeWindowTextColor());
    gfx->DrawText(info.publisher,c.publisher,fmt,font,ThemeWindowDarkerTextColor());
    gfx->DrawText(info.published,c.published,fmt,font,ThemeWindowDarkerTextColor());
    gfx->DrawText(info.drm,c.drm,fmt,font,ThemeWindowDarkerTextColor());
    gfx->DrawText(info.description,c.description,fmt,font,ThemeWindowDarkerTextColor());
}
'''

def apply(root: Path) -> None:
    common_h = root / "src/shared/HomePageCommon.h"
    common_cpp = root / "src/shared/HomePageCommon.cpp"
    sumatra_common = root / "src/shared/SumatraPDFCommon.cpp"
    legacy_sumatra = root / "src/SumatraPDF.cpp"
    home = root / "src/HomePage.cpp"

    replace(common_h, "void EnsureTipsParsed();\n",
            "void EnsureTipsParsed();\n" + API + "\n", "Bookshelf API")
    insert(common_cpp, "int CountHomePageFiles() {", MODEL, "Bookshelf model")
    replace(common_cpp, '#include "DocController.h"\n',
            '#include "DocController.h"\n#include "DocProperties.h"\n', "document metadata enum include")

    replace(sumatra_common, '#include "HomePage.h"\n',
            '#include "HomePage.h"\n#include "HomePageCommon.h"\n', "thumbnail API include")
    replace(sumatra_common,
            "    int idx = VecFind(list, ds);\n    if (idx < 0) {\n        return false;\n    }\n\n    if (HasThumbnail(ds)) {",
            "    bool libraryEntry = BookLibraryFindState(ds->filePath) == ds;\n"
            "    int idx = libraryEntry ? 0 : VecFind(list, ds);\n"
            "    if (!libraryEntry && idx < 0) return false;\n\n    if (HasThumbnail(ds)) {",
            "allow catalogue thumbnails outside FileHistory")
    replace(sumatra_common,
            "        FileState* fs = FileHistoryFindByPath(d->filePath);\n        SetThumbnail(fs, d->bmp);",
            "        FileState* fs = FileHistoryFindByPath(d->filePath);\n"
            "        if (!fs) fs = BookLibraryFindState(d->filePath);\n"
            "        if (fs) { SetThumbnail(fs, d->bmp); d->bmp = nullptr; MaybeRedrawHomePage(); }\n"
            "        else { FreePixmap(d->bmp); d->bmp = nullptr; }",
            "attach thumbnail to matching catalogue state")
    insert(legacy_sumatra, '#include "HomePage.h"', '#include "HomePageCommon.h"',
           "Bookshelf API declaration in document-open handler")
    replace(legacy_sumatra,
            "    bool skipHistory = transient || args->skipHistory || (win->CurrentTab() && win->CurrentTab()->skipHistory);\n",
            "    bool skipHistory = transient || args->skipHistory || (win->CurrentTab() && win->CurrentTab()->skipHistory);\n"
            "    if (!skipHistory) BookLibraryRecordOpened(fullPath, currTab->ctrl, win);\n",
            "record non-transient opens independent from Recent Files")

    replace(home, "    HomeSelection selection;\n    // entry the mouse is on, -1 for none.",
            "    HomeSelection selection;\n    bool libraryMode = true;\n    // entry the mouse is on, -1 for none.", "HomeEntries Bookshelf mode")
    replace(home,
            "    HomeOpenDocCtrl* openDoc = nullptr;\n    // chrome-less About dropdown under the logo; shown after the tooltip delay",
            "    HomeOpenDocCtrl* openDoc = nullptr;\n    VirtText* myBooksTab = nullptr;\n    VirtText* recentTab = nullptr;\n"
            "    // chrome-less About dropdown under the logo; shown after the tooltip delay",
            "Bookshelf tab controls")
    replace(home,
            "    chrome->logoRow->AddItem(chrome->logo);\n    chrome->AddChild(chrome->logoRow);",
            "    chrome->logoRow->AddItem(chrome->logo);\n"
            "    chrome->myBooksTab = new VirtText(Tr(\"My Books\"));\n"
            "    chrome->myBooksTab->font = HomePageFont(13);\n"
            "    chrome->myBooksTab->cursor = CursorId::Hand;\n"
            "    chrome->myBooksTab->onClick = MkFunc1(HomeMyBooksClicked, win);\n"
            "    chrome->logoRow->AddItem(chrome->myBooksTab);\n"
            "    chrome->recentTab = new VirtText(Tr(\"Recently Opened\"));\n"
            "    chrome->recentTab->font = HomePageFont(13);\n"
            "    chrome->recentTab->cursor = CursorId::Hand;\n"
            "    chrome->recentTab->onClick = MkFunc1(HomeRecentClicked, win);\n"
            "    chrome->logoRow->AddItem(chrome->recentTab);\n"
            "    chrome->AddChild(chrome->logoRow);",
            "create native Bookshelf tabs")
    insert(home, "static void HomeViewModeClicked(MainWindow* win, VirtMouseEvent* ev) {", r'''
static void SetHomeLibraryMode(MainWindow* win, bool mode) {
    HomeEntriesCtrl* entries = HomeEntries(win);
    if (!entries || entries->libraryMode == mode) return;
    entries->libraryMode = mode;
    entries->selection.Reset();
    entries->SetActiveEntry(-1);
    win->homePageScrollY = 0;
    win->homePageSelIdx = 0;
    win->DeleteToolTip();
    HomePageInvalidateLayoutCache();
    HomePageRelayout(win);
    win->RedrawAll(true);
}
static void HomeMyBooksClicked(MainWindow* win, VirtMouseEvent*) { SetHomeLibraryMode(win, true); }
static void HomeRecentClicked(MainWindow* win, VirtMouseEvent*) { SetHomeLibraryMode(win, false); }
''', "Bookshelf tab handlers")
    replace(home,
            "    bool canShow = CanAccessDisk() && !HomePageIsListView();",
            "    bool canShow = CanAccessDisk() && !HomePageIsListView() && !libraryMode;",
            "hide Recent remove button in Bookshelf")
    replace(home,
            "        Visibility vis = e->serverOnly ? Visibility::Collapse : Visibility::Visible;",
            "        Visibility vis = (e->serverOnly || entries->libraryMode) ? Visibility::Collapse : Visibility::Visible;",
            "hide Recent pin controls in Bookshelf")
    replace(home,
            "static void DrawHomeThumbnail(Gfx* gfx, ThumbnailLayout& thumb, const StrVec& filterWords, Vec<u8>& highlighted,\n"
            "                              PlatformFont* fontText, Color backgroundColor, bool isRtl) {",
            "static void DrawHomeThumbnail(Gfx* gfx, ThumbnailLayout& thumb, const StrVec& filterWords, Vec<u8>& highlighted,\n"
            "                              PlatformFont* fontText, Color backgroundColor, bool isRtl, bool libraryMode) {",
            "grid renderer library flag")
    replace(home,
            "    float progress = 0;\n    TempStr meta = HomeThumbnailMetaTemp(fs, &progress);\n"
            "    if (progress > 0) {",
            "    float progress = 0;\n    TempStr meta = HomeThumbnailMetaTemp(fs, &progress);\n"
            "    Str path = fs->filePath;\n    TempStr fileName = path::GetBaseNameTemp(path);\n"
            "    if (libraryMode) {\n"
            "        BookLibraryInfo info{};\n"
            "        if (BookLibraryGetInfo(path, &info)) {\n"
            "            if (len(info.title) > 0) fileName = str::DupTemp(info.title);\n"
            "            meta = len(info.author) > 0 ? str::DupTemp(info.author) : TempStr{};\n"
            "        }\n"
            "        progress = 0;\n"
            "    }\n"
            "    if (progress > 0) {",
            "grid captions use catalogue metadata")
    replace(home,
            "    Rect rcName = thumb.rcText;\n    rcName.dy = kThumbsCaptionLineDy;\n    Str path = fs->filePath;\n    TempStr fileName = path::GetBaseNameTemp(path);",
            "    Rect rcName = thumb.rcText;\n    rcName.dy = kThumbsCaptionLineDy;",
            "avoid redeclaring grid caption path and title")

    insert(home, "static void DrawHomeListRow(Gfx* gfx, ThumbnailLayout& thumb, const StrVec& filterWords, Vec<u8>& highlighted,\n",
           DRAW, "Bookshelf table drawing helpers")
    replace(home,
            "static void DrawHomeListRow(Gfx* gfx, ThumbnailLayout& thumb, const StrVec& filterWords, Vec<u8>& highlighted,\n"
            "                            PlatformFont* fontText, Color backgroundColor, bool isRtl, bool isSelected) {\n"
            "    FileState* fs = thumb.fs;",
            "static void DrawHomeListRow(Gfx* gfx, ThumbnailLayout& thumb, const StrVec& filterWords, Vec<u8>& highlighted,\n"
            "                            PlatformFont* fontText, Color backgroundColor, bool isRtl, bool isSelected,\n"
            "                            bool libraryMode) {\n"
            "    if (libraryMode) {\n"
            "        DrawBookLibraryListRow(gfx, thumb, filterWords, highlighted, fontText, backgroundColor, isRtl, isSelected);\n"
            "        return;\n"
            "    }\n"
            "    FileState* fs = thumb.fs;",
            "legacy table renderer dispatch")
    replace(home,
            "        DrawHomeListRow(gfx, *t, *entries->filterWords, *entries->highlighted, fontText, backgroundColor, isRtl,\n"
            "                        isSelected);\n"
            "    } else {\n"
            "        DrawHomeThumbnail(gfx, *t, *entries->filterWords, *entries->highlighted, fontText, backgroundColor, isRtl);",
            "        DrawHomeListRow(gfx, *t, *entries->filterWords, *entries->highlighted, fontText, backgroundColor, isRtl,\n"
            "                        isSelected, entries->libraryMode);\n"
            "    } else {\n"
            "        DrawHomeThumbnail(gfx, *t, *entries->filterWords, *entries->highlighted, fontText, backgroundColor, isRtl,\n"
            "                          entries->libraryMode);",
            "entry renderer dispatch")

    replace(home, "    bool hasTip = false;\n\n    ~HomePageLayout();",
            "    bool hasTip = false;\n    Rect rcBookLibraryHeader;\n\n    ~HomePageLayout();", "Home layout header rect")
    replace(home, "    Rect rcTip;\n    Rect rcFreqRead;",
            "    Rect rcTip;\n    Rect rcBookLibraryHeader;\n    bool libraryMode = true;\n    Rect rcFreqRead;", "Home layout cache fields")
    replace(home,
            "    if (c.listView != HomePageIsListView()) {\n        return false;\n    }",
            "    if (c.listView != HomePageIsListView()) return false;\n"
            "    HomeEntriesCtrl* entries = HomeEntries(win);\n"
            "    if (c.libraryMode != (entries && entries->libraryMode)) return false;",
            "cache distinguishes Bookshelf")
    replace(home,
            "    c.listView = HomePageIsListView();\n    c.sortByFreq = gSettings && gSettings->homePageSortByFrequentlyRead;",
            "    c.listView = HomePageIsListView();\n"
            "    HomeEntriesCtrl* entries = HomeEntries(l.win);\n"
            "    c.libraryMode = entries && entries->libraryMode;\n"
            "    c.rcBookLibraryHeader = l.rcBookLibraryHeader;\n"
            "    c.sortByFreq = gSettings && gSettings->homePageSortByFrequentlyRead;",
            "save Bookshelf mode and header")
    replace(home,
            "    OffsetThumbnailLayouts(c.thumbs, dy);\n    c.scrollY = scrollY;\n\n"
            "    l.rcThumbsArea = c.rcThumbsArea;\n    l.rcSearchBorder = c.rcSearchBorder;",
            "    OffsetThumbnailLayouts(c.thumbs, dy);\n    c.scrollY = scrollY;\n\n"
            "    l.rcThumbsArea = c.rcThumbsArea;\n"
            "    l.rcBookLibraryHeader = c.rcBookLibraryHeader;\n"
            "    l.rcSearchBorder = c.rcSearchBorder;",
            "restore Bookshelf header from cache")
    replace(home,
            "    chrome->logo->font = HomeBrandFont();\n    Size logoRowSize = chrome->logoRow->GetIdealSize();",
            "    chrome->logo->font = HomeBrandFont();\n"
            "    chrome->myBooksTab->SetText(Tr(\"My Books\"));\n"
            "    chrome->recentTab->SetText(Tr(\"Recently Opened\"));\n"
            "    chrome->myBooksTab->font = HomePageFont(13);\n"
            "    chrome->recentTab->font = HomePageFont(13);\n"
            "    Size logoRowSize = chrome->logoRow->GetIdealSize();",
            "measure native tab labels")
    replace(home,
            "    chrome->logoRow->SetBounds(l.rcLogo);\n    if (chrome->aboutHover && chrome->aboutHover->IsVisible()) {",
            "    chrome->logoRow->SetBounds(l.rcLogo);\n"
            "    bool libraryMode = entries->libraryMode;\n"
            "    chrome->myBooksTab->withUnderline = libraryMode;\n"
            "    chrome->recentTab->withUnderline = !libraryMode;\n"
            "    chrome->myBooksTab->SetColor(kColText, libraryMode ? ThemeWindowTextColor() : ThemeWindowDarkerTextColor());\n"
            "    chrome->recentTab->SetColor(kColText, !libraryMode ? ThemeWindowTextColor() : ThemeWindowDarkerTextColor());\n"
            "    if (chrome->aboutHover && chrome->aboutHover->IsVisible()) {",
            "style active Bookshelf tab")
    replace(home,
            "    const auto& selection = HomeEntries(win)->selection;\n    if (!HomePageIsListView() && !HomeSearchHasFocus(win)) {",
            "    if (HomeEntries(win)->libraryMode && !l.rcBookLibraryHeader.IsEmpty())\n"
            "        DrawBookLibraryTableHeader(gfx, l.rcBookLibraryHeader);\n"
            "    const auto& selection = HomeEntries(win)->selection;\n    if (!HomePageIsListView() && !HomeSearchHasFocus(win)) {",
            "draw sticky table header")
    replace(home,
            "    l.rcTip = c.rcTip;\n    l.hasTip = c.hasTip;\n    l.thumbnails = c.thumbs;\n    DrawHomePageLayout(l);",
            "    l.rcTip = c.rcTip;\n    l.hasTip = c.hasTip;\n"
            "    l.rcBookLibraryHeader = c.rcBookLibraryHeader;\n"
            "    l.thumbnails = c.thumbs;\n    DrawHomePageLayout(l);",
            "copy sticky header to paint")

    replace(home,
            "static void LayoutHomePage(HomePageLayout& l) {\n    EnsureTipsParsed();\n\n"
            "    Vec<FileState*> allFileStates;\n    if (gSettings->homePageSortByFrequentlyRead) {",
            "static void LayoutHomePage(HomePageLayout& l) {\n    EnsureTipsParsed();\n"
            "    auto* win = l.win;\n"
            "    HomeEntriesCtrl* entries = HomeEntries(win);\n"
            "    bool libraryMode = entries && entries->libraryMode;\n"
            "    bool showList = HomePageIsListView();\n"
            "    Vec<FileState*> allFileStates;\n"
            "    if (libraryMode) BookLibraryCollectFiles(HomeSearchQueryTemp(win), allFileStates, l.filterWords);\n"
            "    else if (gSettings->homePageSortByFrequentlyRead) {",
            "Windows layout loads independent catalogue")
    replace(home,
            "    auto rc = l.rc;\n    auto* win = l.win;\n\n    TempStr searchQuery = HomeSearchQueryTemp(win);",
            "    auto rc = l.rc;\n\n    TempStr searchQuery = HomeSearchQueryTemp(win);",
            "remove duplicate layout locals")
    replace(home,
            "    if (hasFilter) {\n        SplitFilterToWords(searchQuery, l.filterWords);\n    }",
            "    if (hasFilter && !libraryMode) SplitFilterToWords(searchQuery, l.filterWords);",
            "preserve metadata search terms")
    replace(home,
            "        if (hasFilter) {\n            TempStr baseName = path::GetBaseNameTemp(fs->filePath);",
            "        if (hasFilter && !libraryMode) {\n            TempStr baseName = path::GetBaseNameTemp(fs->filePath);",
            "avoid basename-only filter in Bookshelf")
    replace(home,
            "    ServerFilesEnsureListed();\n    AppendServerOnlyFiles(fileStates, l.filterWords);",
            "    if (!libraryMode) {\n"
            "        ServerFilesEnsureListed();\n"
            "        AppendServerOnlyFiles(fileStates, l.filterWords);\n"
            "    }",
            "exclude server-only files from the personal Bookshelf")
    replace(home,
            "    int thumbsContentWidth = (thumbsColsForLayout * frame.dx) + ((thumbsColsForLayout - 1) * kThumbsSpaceBetweenX);\n",
            "    int thumbsContentWidth = (thumbsColsForLayout * frame.dx) + ((thumbsColsForLayout - 1) * kThumbsSpaceBetweenX);\n"
            "    if (libraryMode && showList) {\n"
            "        thumbsStartX = DpiScale(kInnerPadding);\n"
            "        thumbsContentWidth = std::max(0, rc.dx - (2 * thumbsStartX));\n"
            "    }\n",
            "full-width Bookshelf table")
    replace(home,
            "    bool showList = HomePageIsListView();\n    // Leave room above the first row",
            "    int libraryHeaderDy = (libraryMode && showList) ? DpiScale(30) : 0;\n"
            "    // Leave room above the first row",
            "reserve sticky table-header height")
    replace(home,
            "        thumbsContentDy = nFiles * kHomeListRowDy;",
            "        thumbsContentDy = (nFiles * kHomeListRowDy) + libraryHeaderDy;",
            "include table header in scroll extent")
    replace(home,
            "    Point ptOff(thumbsStartX, thumbsTopY + thumbsContentPadTop - scrollY);",
            "    Point ptOff(thumbsStartX, thumbsTopY + thumbsContentPadTop + libraryHeaderDy - scrollY);",
            "start table rows below header")
    replace(home,
            "        if (isRtl) {\n            listX = rc.dx - thumbsStartX - thumbsContentWidth;\n        }\n        int listIconDx",
            "        if (isRtl) listX = rc.dx - thumbsStartX - thumbsContentWidth;\n"
            "        l.rcBookLibraryHeader = libraryHeaderDy > 0\n"
            "            ? Rect(listX, thumbsTopY, thumbsContentWidth, libraryHeaderDy) : Rect{};\n"
            "        int listIconDx",
            "calculate sticky header geometry")
    replace(home,
            "    return gSettings && SettingsRememberOpenedFiles() && gSettings->showStartPage;",
            "    return gSettings && gSettings->showStartPage;",
            "keep My Books visible without Recent Files tracking")
    replace(home,
            "    TempStr cue = fmt(Tr(\"Search %d files (Ctrl + F)\").s, CountHomePageFiles());",
            "    HomeEntriesCtrl* entries = HomeEntries(win);\n"
            "    TempStr cue = entries && entries->libraryMode\n"
            "        ? fmt(Tr(\"Search %d books\").s, BookLibraryCount())\n"
            "        : fmt(Tr(\"Search %d files (Ctrl + F)\").s, CountHomePageFiles());",
            "Bookshelf search count")
    replace(home,
            "        Vec<FileState*> files;\n        StrVec filterWords;\n        CollectHomePageFiles(HomeSearchQueryTemp(win), files, filterWords);\n"
            "        AppendServerOnlyFiles(files, filterWords);",
            "        Vec<FileState*> files;\n        StrVec filterWords;\n"
            "        HomeEntriesCtrl* entries = HomeEntries(win);\n"
            "        bool libraryMode = entries && entries->libraryMode;\n"
            "        if (libraryMode) BookLibraryCollectFiles(HomeSearchQueryTemp(win), files, filterWords);\n"
            "        else {\n"
            "            CollectHomePageFiles(HomeSearchQueryTemp(win), files, filterWords);\n"
            "            AppendServerOnlyFiles(files, filterWords);\n"
            "        }",
            "cache compares correct data source")

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    root = p.parse_args().source.resolve()
    if not (root / "premake5.lua").is_file() or not (root / ".git").exists():
        p.error("source must be a SumatraPDF Git checkout")
    try:
        subprocess.check_call(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", REV, "HEAD"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except subprocess.CalledProcessError:
        rev = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        raise RuntimeError(f"Expected pinned upstream {REV} in branch ancestry; HEAD is {rev}.")
    apply(root)
    print("Applied native My Books catalogue. Recently Opened remains separate.")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        raise SystemExit(1)

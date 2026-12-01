#!/usr/bin/env python3
"""Apply native My Books catalogue support to the pinned SumatraPDF revision."""
from pathlib import Path
import argparse
import subprocess
import sys

REV = "a771059537f93b8a89755aa96dabd3980c04b5c2"

def replace(path: Path, old: str, new: str, label: str) -> None:
    # The workflow always starts from a clean upstream checkout. Do not try
    # to infer whether a replacement has already happened by looking for the
    # new text: for shortening replacements it can be a substring of old,
    # which would make the patch silently skip the edit.
    src = path.read_text(encoding="utf-8")
    n = src.count(old)
    if n != 1:
        raise RuntimeError(f"{label}: expected one original anchor in {path}, found {n}")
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
int BookLibraryScanFolder(Str folder, MainWindow* win);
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
static bool gBookLibraryEscapedFields = false;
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
    char* src = (char*)row->s;
    int out = 0;
    for (int i = 0; i < p; i++) {
        char ch = src[i];
        if (gBookLibraryEscapedFields && ch == '\\' && i + 1 < p) {
            char next = src[i + 1];
            if (next == 'n') { ch = '\n'; i++; }
            else if (next == 'r') { ch = '\r'; i++; }
            else if (next == '\\') { ch = '\\'; i++; }
            else if (next == 'x' && i + 3 < p && src[i + 2] == '1' && src[i + 3] == 'f') {
                ch = kBookLibrarySep; i += 3;
            }
        }
        src[out++] = ch;
    }
    *field = Str(src, out);
    *row = Str(row->s + p + 1, row->len - p - 1);
    return true;
}

static void BookLibraryAppendField(str::Builder& out, Str value) {
    for (int i = 0; i < len(value); i++) {
        char ch = value.s[i];
        if (ch == '\\') out.Append(StrL("\\\\"));
        else if (ch == '\n') out.Append(StrL("\\n"));
        else if (ch == '\r') out.Append(StrL("\\r"));
        else if (ch == kBookLibrarySep) out.Append(StrL("\\x1f"));
        else out.Append(Str(&ch, 1));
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
    gBookLibraryEscapedFields = true;
    out.Append(StrL("# SumatraBookshelf-v2\n"));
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
    str::Free(data);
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
    gBookLibraryEscapedFields = false;
    if (size <= 0) return;
    Str data = file::ReadFile(path);
    AutoFree freeData(data.s);
    int headerEnd = str::IndexOfChar(data, '\n');
    if (headerEnd >= 0 && str::Eq(Str(data.s, headerEnd), StrL("# SumatraBookshelf-v2"))) {
        gBookLibraryEscapedFields = true;
        data = Str(data.s + headerEnd + 1, data.len - headerEnd - 1);
    }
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
static void BookLibraryPrepareFullPageThumbnail(FileState* fs) {
    if (!fs) return;
    Pixmap* oldThumb = LoadThumbnail(fs);
    bool valid = oldThumb && HasThumbnail(fs);
    // Older builds stored the top strip of a page in a landscape thumbnail.
    // Also remove stale thumbnails so the missing-thumbnail queue won't mistake
    // an old cache file for a current full-page cover.
    if (!valid || oldThumb->width > kThumbnailFullDx) {
        if (fs->thumbnail) RemoveThumbnail(fs);
        else DeleteThumbnailForFile(fs->filePath);
    }
}


int BookLibraryScanFolder(Str folder, MainWindow* win) {
    if (!win || len(folder) == 0 || !CanAccessDisk() || !HasPermission(Perm::SavePreferences) ||
        gPluginMode || !dir::Exists(folder)) return 0;
    BookLibraryEnsureLoaded();
    int added = 0;
    DirIter scan(folder);
    scan.includeFiles = true;
    scan.includeDirs = false;
    scan.recurse = true;
    for (DirIterEntry* de : scan) {
        if (!de || !de->isFile || len(de->filePath) == 0) continue;
        FileType ft = GuessFileTypeFromName(de->filePath, true);
        if (!BookLibrarySupported(ft)) continue;
        int existing = BookLibraryIndexOf(de->filePath);
        TempStr ext = path::GetExtTemp(de->filePath);
        TempStr format = len(ext) > 1 ? str::DupTemp(Str(ext.s + 1, ext.len - 1)) : str::DupTemp(ext);
        str::ToUpperInPlace(format);
        BookLibraryEntry* e = existing >= 0 ? &gBookLibrary[existing]
            : BookLibraryUpsert(de->filePath, {}, {}, {}, {}, format, {}, {}, {}, {}, {}, {});
        if (existing < 0) added++;
        // Also backfill covers for books discovered by an earlier scan.
        if (e) BookLibraryPrepareFullPageThumbnail(e->fs);
    }
    if (added > 0) BookLibrarySave();
    MaybeRedrawHomePage();
    // One sequential worker queue handles all missing catalogue covers.
    RegenerateMissingThumbnails();
    return added;
}

void BookLibraryRecordOpened(Str path, DocController* ctrl, MainWindow* win) {
    if (!win || len(path) == 0 || !CanAccessDisk() || !HasPermission(Perm::SavePreferences) ||
        gPluginMode || !file::Exists(path) || path::GetType(path) == path::Type::Dir) return;
    BookLibraryEnsureLoaded();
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
        description = ctrl->GetPropertyTemp(DocProp::Subject);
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
    if (e) { BookLibraryPrepareFullPageThumbnail(e->fs); CreateThumbnailForFile(win, e->fs, true); }
    MaybeRedrawHomePage();
}
'''

DRAW = r'''
struct BookLibraryColumnRects {
    Rect cover, title, author, tags, format, lastRead;
};
static BookLibraryColumnRects BookLibraryColumns(Rect row) {
    BookLibraryColumnRects c{};
    int pad = DpiScale(6), gap = DpiScale(8);
    int coverWidth = DpiScale(118);
    int available = std::max(0, row.dx - (2 * pad) - coverWidth - (6 * gap));
    int titleWidth = (available * 22) / 100;
    int authorWidth = (available * 18) / 100;
    int tagsWidth = (available * 21) / 100;
    int formatWidth = (available * 14) / 100;
    int lastReadWidth = available - titleWidth - authorWidth - tagsWidth - formatWidth;
    int x = row.x + pad;
    auto next = [&](Rect* r, int w) {
        *r = {x, row.y, w, row.dy};
        x += r->dx + gap;
    };
    next(&c.cover, coverWidth);
    next(&c.title, titleWidth);
    next(&c.author, authorWidth);
    next(&c.tags, tagsWidth);
    next(&c.format, formatWidth);
    next(&c.lastRead, lastReadWidth);
    if (IsUIRtl()) {
        Rect* cols[] = {&c.cover, &c.title, &c.author, &c.tags, &c.format, &c.lastRead};
        for (Rect* r : cols) r->x = row.x + row.dx - (r->x - row.x) - r->dx;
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
    gfx->DrawLine(Rect(row.x, row.y + row.dy - 1, row.dx, 0), ThemeEdgeColor());
    PlatformFont* font = HomePageFont(13);
    Color col = ThemeWindowDarkerTextColor();
    u32 fmt = BookLibraryTextFormat(IsUIRtl());
    gfx->DrawText(Tr("Title"), c.title, fmt, font, col);
    gfx->DrawText(Tr("Author"), c.author, fmt, font, col);
    gfx->DrawText(Tr("Tags"), c.tags, fmt, font, col);
    gfx->DrawText(Tr("Format"), c.format, fmt, font, col);
    gfx->DrawText(Tr("Last Read"), c.lastRead, fmt, font, col);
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
        gfx->DrawLine(Rect(row.x, row.y + row.dy - 1, row.dx, 0),
                      AccentColor(ThemeMainWindowBackgroundColor(), 30));
    BookLibraryColumnRects c = BookLibraryColumns(row);
    Rect coverBox(c.cover.x, row.y + ((row.dy - DpiScale(158)) / 2), c.cover.dx, DpiScale(158));
    Pixmap* cover = LoadThumbnail(fs);
    if (cover) {
        gfx->DrawPixmap(cover, FitRectInRect(Size(cover->width, cover->height), coverBox));
        thumb.szThumb = Size(cover->width, cover->height);
    } else {
        gfx->FillRect(coverBox, ThemeControlBackgroundColor());
    }
    u32 fmt = BookLibraryTextFormat(rtl);
    TempStr title = len(info.title) > 0 ? str::DupTemp(info.title) : path::GetBaseNameTemp(fs->filePath);
    DrawMaybeHighlightedText(gfx, c.title, title, words, highlighted, bg, rtl, false, fmt, font,
                             ThemeWindowTextColor());
    gfx->DrawText(info.author, c.author, fmt, font, ThemeWindowTextColor());
    gfx->DrawText(info.tags, c.tags, fmt, font, ThemeWindowDarkerTextColor());
    gfx->DrawText(info.format, c.format, fmt, font, ThemeWindowTextColor());
    gfx->DrawText(info.lastRead, c.lastRead, fmt, font, ThemeWindowTextColor());
}
'''

def apply(root: Path) -> None:
    common_h = root / "src/shared/HomePageCommon.h"
    common_cpp = root / "src/shared/HomePageCommon.cpp"
    sumatra_common = root / "src/shared/SumatraPDFCommon.cpp"
    sumatra_common_h = root / "src/shared/SumatraPDFCommon.h"
    thumbnail_common_cpp = root / "src/shared/FileThumbnailsCommon.cpp"
    legacy_sumatra = root / "src/SumatraPDF.cpp"
    home = root / "src/HomePage.cpp"

    replace(common_h, "void EnsureTipsParsed();\n",
            "void EnsureTipsParsed();\n" + API + "\n", "Bookshelf API")
    insert(common_cpp, "int CountHomePageFiles() {", MODEL, "Bookshelf model")
    replace(common_cpp, '#include "DocController.h"\n',
            '#include "DocController.h"\n#include "DocProperties.h"\n#include "FileThumbnails.h"\n', "document metadata enum include")

    replace(sumatra_common, '#include "HomePage.h"\n',
            '#include "HomePage.h"\n#include "HomePageCommon.h"\n', "thumbnail API include")
    replace(sumatra_common_h,
            "    EngineBase* engine = nullptr;\n    Pixmap* bmp = nullptr;",
            "    EngineBase* engine = nullptr;\n    Pixmap* bmp = nullptr;\n    bool fullPage = false;",
            "carry full-page flag through thumbnail worker")
    replace(sumatra_common_h,
            "void CreateThumbnailForFile(MainWindow* win, FileState* ds);",
            "void CreateThumbnailForFile(MainWindow* win, FileState* ds, bool fullPage = false);",
            "expose full-page thumbnail option")

    replace(sumatra_common,
            "    int idx = VecFind(list, ds);\n    if (idx < 0) {\n        return false;\n    }\n\n    if (HasThumbnail(ds)) {",
            "    bool libraryEntry = BookLibraryFindState(ds->filePath) == ds;\n"
            "    int idx = libraryEntry ? 0 : VecFind(list, ds);\n"
            "    if (!libraryEntry && idx < 0) return false;\n\n    if (HasThumbnail(ds)) {",
            "allow catalogue thumbnails outside FileHistory")

    replace(sumatra_common,
            "        VecAppend(data->files, NewThumbnailData(fs));\n"
            "    }\n"
            "    return data;",
            "        VecAppend(data->files, NewThumbnailData(fs));\n"
            "    }\n"
            "    Vec<FileState*> libraryFiles;\n"
            "    StrVec unusedWords;\n"
            "    BookLibraryCollectFiles({}, libraryFiles, unusedWords);\n"
            "    for (FileState* fs : libraryFiles) {\n"
            "        if (!fs || len(fs->filePath) == 0) continue;\n"
            "        bool openElsewhere = which == ThumbnailsToMake::Missing && gSettings->showStartPage &&\n"
            "                             FindMainWindowByFile(fs->filePath, false) != nullptr;\n"
            "        if (openElsewhere) continue;\n"
            "        bool found = false;\n"
            "        for (CreateThumbnailFromFileData* item : data->files) {\n"
            "            if (str::EqI(item->filePath, fs->filePath)) {\n"
            "                item->fullPage = true;\n"
            "                found = true;\n"
            "                break;\n"
            "            }\n"
            "        }\n"
            "        if (!found) {\n"
            "            CreateThumbnailFromFileData* item = NewThumbnailData(fs);\n"
            "            item->fullPage = true;\n"
            "            VecAppend(data->files, item);\n"
            "        }\n"
            "    }\n"
            "    return data;",
            "include Bookshelf covers in sequential thumbnail queue")

    replace(sumatra_common,
            "static void CreateThumbnailFromFileAsync(FileState* ds, EngineBase* engine);",
            "static void CreateThumbnailFromFileAsync(FileState* ds, EngineBase* engine, bool fullPage);",
            "forward full-page option through thumbnail async path")
    replace(sumatra_common,
            "static Pixmap* RenderEngineThumbnail(EngineBase* engine) {",
            "static Pixmap* RenderEngineThumbnail(EngineBase* engine, bool fullPage = false) {",
            "allow full-page thumbnail rendering")
    replace(sumatra_common,
            "    pageRect = engine->Transform(pageRect, 1, 1.0f, 0);\n    Size frame = ThumbnailFrameSize();",
            "    pageRect = engine->Transform(pageRect, 1, 1.0f, 0);\n    Size frame = fullPage ? Size(kThumbnailFullDx, kThumbnailFullDy) : ThumbnailFrameSize();",
            "use portrait frame for full-page catalogue covers")

    replace(sumatra_common,
            "    if (ThumbnailsAreFullPage()) {\n        zoom = std::min(zoom, (float)frame.dy / pageRect.dy);",
            "    if (fullPage || ThumbnailsAreFullPage()) {\n        zoom = std::min(zoom, (float)frame.dy / pageRect.dy);",
            "don't crop Bookshelf covers")
    replace(thumbnail_common_cpp,
            "    if (ThumbnailsAreFullPage()) {\n        return sz.dx <= kThumbnailFullDx && sz.dy <= kThumbnailFullDy;\n    }\n    return sz.dx == kThumbnailLegacyDx && sz.dy <= kThumbnailLegacyDy;",
            "    if (ThumbnailsAreFullPage()) {\n        return sz.dx <= kThumbnailFullDx && sz.dy <= kThumbnailFullDy;\n    }\n"
            "    return (sz.dx == kThumbnailLegacyDx && sz.dy <= kThumbnailLegacyDy) ||\n"
            "           (sz.dx <= kThumbnailFullDx && sz.dy <= kThumbnailFullDy);",
            "keep full-page catalogue covers valid in legacy mode")

    replace(sumatra_common,
            "void CreateThumbnailForFile(MainWindow* win, FileState* ds) {",
            "void CreateThumbnailForFile(MainWindow* win, FileState* ds, bool fullPage) {",
            "accept full-page thumbnail option")
    replace(sumatra_common,
            "    CreateThumbnailFromFileAsync(ds, shared);",
            "    CreateThumbnailFromFileAsync(ds, shared, fullPage);",
            "pass full-page option to thumbnail async job")
    replace(sumatra_common,
            "static void CreateThumbnailFromFileAsync(FileState* ds, EngineBase* engine) {",
            "static void CreateThumbnailFromFileAsync(FileState* ds, EngineBase* engine, bool fullPage) {",
            "accept full-page async flag")
    replace(sumatra_common,
            "    d->engine = engine;\n    d->fileEBookUI = CopyFileEBookUI(ds->eBookUI);",
            "    d->engine = engine;\n    d->fullPage = fullPage;\n    d->fileEBookUI = CopyFileEBookUI(ds->eBookUI);",
            "store full-page flag in worker data")
    replace(sumatra_common,
            "    if (!engine) {\n        return nullptr;\n    }\n    Pixmap* bmp = RenderEngineThumbnail(engine);\n    engine->Release();\n    d->engine = nullptr;",
            "    if (!engine) {\n        return nullptr;\n    }\n    Pixmap* bmp = RenderEngineThumbnail(engine, d->fullPage);\n    engine->Release();\n    d->engine = nullptr;",
            "render catalogue full-page image")
    replace(sumatra_common,
            "        FileState* fs = FileHistoryFindByPath(d->filePath);\n        SetThumbnail(fs, d->bmp);",
            "        FileState* fs = BookLibraryFindState(d->filePath);\n"
            "        if (!fs) fs = FileHistoryFindByPath(d->filePath);\n"
            "        if (fs) { SetThumbnail(fs, d->bmp); d->bmp = nullptr; MaybeRedrawHomePage(); }\n"
            "        else { FreePixmap(d->bmp); d->bmp = nullptr; }",
            "attach completed thumbnail to Bookshelf state")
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

    replace(home,
            "    if (HomePageIsListView()) {\n"
            "        DrawHomeListRow(gfx, *t, *entries->filterWords, *entries->highlighted, fontText, backgroundColor, isRtl,\n"
            "                        isSelected, entries->libraryMode);\n"
            "    } else {",
            "    if (HomePageIsListView() || entries->libraryMode) {\n"
            "        DrawHomeListRow(gfx, *t, *entries->filterWords, *entries->highlighted, fontText, backgroundColor, isRtl,\n"
            "                        isSelected, entries->libraryMode);\n"
            "    } else {",
            "My Books grid mode uses wide row renderer")


    replace(home,
            "    if (HomePageIsListView()) {\n        return t.rcListRow;\n    }\n",
            "    if (!t.rcListRow.IsEmpty()) {\n        return t.rcListRow;\n    }\n",
            "use row geometry for Bookshelf hit testing")
    replace(home,
            "    if (HomePageIsListView()) {\n        // list: outline is the row, 1px shorter (separator line), with 0.5rem",
            "    if (!t.rcListRow.IsEmpty()) {\n        // list: outline is the row, 1px shorter (separator line), with 0.5rem",
            "use row selection bounds")
    replace(home,
            "    if (HomePageIsListView()) {\n        win->homePageSelIdx = 0;\n        return;\n    }",
            "    if (HomePageIsListView() || (HomeEntries(win) && HomeEntries(win)->libraryMode)) {\n        win->homePageSelIdx = 0;\n        return;\n    }",
            "search return for row-mode catalogue")
    replace(home,
            "    int nCols = HomePageIsListView() ? 1 : HomeGridColumnCount(win);\n    int delta;\n    if (HomePageIsListView()) {",
            "    bool rowLayout = HomePageIsListView() || (entries && entries->libraryMode);\n    int nCols = rowLayout ? 1 : HomeGridColumnCount(win);\n    int delta;\n    if (rowLayout) {",
            "single-column keyboard navigation for catalogue rows")
    replace(home,
            "            win->homePageSearchReturnCol = HomePageIsListView() ? 0 : (idx % nCols);",
            "            win->homePageSearchReturnCol = rowLayout ? 0 : (idx % nCols);",
            "search restores the first row column")
    replace(home,
            "    int lineDy = HomePageIsListView() ? kHomeListRowDy : ThumbnailFrameSize().dy + kThumbsSpaceBetweenY;",
            "    HomeEntriesCtrl* entries = HomeEntries(win);\n"
            "    int lineDy = (entries && entries->libraryMode) ? DpiScale(170)\n"
            "        : (HomePageIsListView() ? kHomeListRowDy : ThumbnailFrameSize().dy + kThumbsSpaceBetweenY);",
            "scroll full-height catalogue rows")
    replace(home,
            "    int thumbsRowDy = HomePageIsListView() ? kHomeListRowDy : ThumbnailFrameSize().dy + kThumbsSpaceBetweenY;",
            "    HomeEntriesCtrl* entries = HomeEntries(win);\n"
            "    int thumbsRowDy = (entries && entries->libraryMode) ? DpiScale(170)\n"
            "        : (HomePageIsListView() ? kHomeListRowDy : ThumbnailFrameSize().dy + kThumbsSpaceBetweenY);",
            "mouse-wheel catalogue row scrolling")
    replace(home,
            "    } else if (HomePageIsListView()) {\n        HomeEntriesCtrl* entries = HomeEntries(win);",
            "    } else if (HomePageIsListView() || (HomeEntries(win) && HomeEntries(win)->libraryMode)) {\n"
            "        HomeEntriesCtrl* entries = HomeEntries(win);",
            "clear hover tip when leaving Bookshelf row")
    replace(home,
            "    if (!win || HomePageIsListView() || HomeSearchHasFocus(win)) {",
            "    if (!win || HomePageIsListView() || (HomeEntries(win) && HomeEntries(win)->libraryMode) || HomeSearchHasFocus(win)) {",
            "disable selection tooltip in row-mode My Books")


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
            "    bool showList = HomePageIsListView() || libraryMode;\n"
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


    # Larger, more legible Bookshelf rows; regular Recent rows keep their original metrics.
    toolbar_common = root / "src/shared/ToolbarCommon.cpp"
    svg_icons_h = root / "src/shared/SvgIcons.h"
    svg_icons_cpp = root / "src/shared/SvgIcons.cpp"
    commands_h = root / "src/shared/Commands.h"
    commands_cpp = root / "src/shared/Commands.cpp"
    commands_gen = root / "cmd/gen-commands.ts"

    replace(common_cpp, '#include "base/Dict.h"\n',
            '#include "base/Dict.h"\n#include "base/DirScan.h"\n', "directory scan support")

    replace(commands_gen,
            r'''    "CmdLocateFile", "Locate File...",
];''',
            r'''    "CmdLocateFile", "Locate File...",
    "CmdBookLibraryScanFolder", "Scan and Add Folder",
];''', "register folder scan command in generator")
    replace(commands_h,
            r'''    CmdLocateFile = 604,

    CmdLast = 604,''',
            r'''    CmdLocateFile = 604,
    CmdBookLibraryScanFolder = 605,

    CmdLast = 605,''', "add folder scan command id")
    replace(commands_cpp,
            r'''    {CmdLocateFile, "CmdLocateFile\0", StrL("Locate File...")},
};''',
            r'''    {CmdLocateFile, "CmdLocateFile\0", StrL("Locate File...")},
    {CmdBookLibraryScanFolder, "CmdBookLibraryScanFolder\0", StrL("Scan and Add Folder")},
};''', "add folder scan command name")

    replace(svg_icons_h, "extern const char* gIconSearch;\n",
            "extern const char* gIconSearch;\nextern const char* gIconFolderPlus;\n", "declare folder-plus icon")
    replace(svg_icons_cpp,
            "// https://github.com/tabler/tabler-icons/blob/main/icons/outline/list-search.svg",
            r'''// https://github.com/tabler/tabler-icons/blob/main/icons/outline/folder-plus.svg
const char* gIconFolderPlus =
    R"(<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" stroke-width="1" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M3 7a2 2 0 0 1 2 -2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1 -2 2H5a2 2 0 0 1 -2 -2z" />
  <path d="M12 13h6" />
  <path d="M15 10v6" />
</svg>)";

// https://github.com/tabler/tabler-icons/blob/main/icons/outline/list-search.svg''',
            "define folder-plus icon")
    replace(toolbar_common,
            '    {gIconSearch, CmdFindFirst, TrN("Find")},\n',
            '    {gIconSearch, CmdFindFirst, TrN("Find")},\n'
            '    {gIconFolderPlus, CmdBookLibraryScanFolder, TrN("Scan and Add Folder")},\n',
            "put folder scan beside Find")
    replace(toolbar_common,
            r'''        case CmdFindFirst:
            // CHM has its own find bar even though NeedsFindUI() is false for
            // it; show the Search button so it's reachable
            return NeedsFindUI(win) || IsBrowserDocController(win->ctrl);
        case CmdFindNext:''',
            r'''        case CmdFindFirst:
            // CHM has its own find bar even though NeedsFindUI() is false for
            // it; show the Search button so it's reachable
            return NeedsFindUI(win) || IsBrowserDocController(win->ctrl);
        case CmdBookLibraryScanFolder:
            return CanAccessDisk() && !gPluginMode;
        case CmdFindNext:''', "make folder scan toolbar command visible")
    replace(toolbar_common,
            r'''        case PageInfoId:
            return true;
    }

    bool remove, disable;''',
            r'''        case PageInfoId:
            return true;
        case CmdBookLibraryScanFolder:
            return CanAccessDisk() && !gPluginMode;
    }

    bool remove, disable;''', "enable folder scan without open document")

    replace(legacy_sumatra,
            r'''        case CmdLocateFile:
            if (win->IsCurrentTabAbout()) {
                HomePageLocateFile(win, HomePageSelectedFilePathTemp(win));
            }
            break;''',
            r'''        case CmdLocateFile:
            if (win->IsCurrentTabAbout()) {
                HomePageLocateFile(win, HomePageSelectedFilePathTemp(win));
            }
            break;

        case CmdBookLibraryScanFolder: {
            if (!CanAccessDisk() || gPluginMode) break;
            TempStr startDir = KnownFolderTemp(FOLDERID_Documents);
            TempStr folder = AskForFolderTemp(win->hwndFrame, Tr("Select a folder to scan and add to My Books"), startDir);
            if (len(folder) > 0) {
                int added = BookLibraryScanFolder(folder, win);
                logf("Bookshelf folder scan added %d supported files from %s\n", added, folder);
            }
            break;
        }''', "wire folder selection to Bookshelf scanner")

    replace(home,
            r'''    ~HomeEntryCtrl() override;
    void Paint(VirtPaintCtx&) override;''',
            r'''    ~HomeEntryCtrl() override;
    void OnGetTooltip(VirtTooltipEvent*);
    void Paint(VirtPaintCtx&) override;''', "declare description tooltip callback")
    replace(home,
            r'''HomeEntryCtrl::HomeEntryCtrl() {
    cursor = CursorId::Hand;
}''',
            r'''HomeEntryCtrl::HomeEntryCtrl() {
    cursor = CursorId::Hand;
    onGetTooltip = MkMethod1<HomeEntryCtrl, VirtTooltipEvent*, &HomeEntryCtrl::OnGetTooltip>(this);
}

void HomeEntryCtrl::OnGetTooltip(VirtTooltipEvent* ev) {
    auto* entries = (HomeEntriesCtrl*)parent;
    if (!entries || !entries->libraryMode) return;
    BookLibraryInfo info{};
    if (BookLibraryGetInfo(filePath, &info) && len(info.description) > 0)
        ev->tip = str::DupTemp(info.description);
}''', "show multiline description only on hover")
    replace(home,
            r'''    PlatformFont* fontText = HomePageFont(13);
    Color backgroundColor = ThemeMainWindowBackgroundColor();''',
            r'''    PlatformFont* fontText = HomePageFont(entries->libraryMode ? 15 : 13);
    Color backgroundColor = ThemeMainWindowBackgroundColor();''', "increase Bookshelf row font size")

    # Use larger row/cover geometry only while the My Books list is active.
    replace(home,
            r'''    int libraryHeaderDy = (libraryMode && showList) ? DpiScale(30) : 0;
    // Leave room above the first row''',
            r'''    int libraryHeaderDy = (libraryMode && showList) ? DpiScale(36) : 0;
    int libraryRowDy = (libraryMode && showList) ? DpiScale(170) : kHomeListRowDy;
    int libraryThumbDx = (libraryMode && showList) ? DpiScale(118) : kHomeListThumbDx;
    int libraryThumbDy = (libraryMode && showList) ? DpiScale(158) : kHomeListThumbDy;
    // Leave room above the first row''', "enlarge Bookshelf row geometry")
    replace(home, "thumbsContentDy = (nFiles * kHomeListRowDy) + libraryHeaderDy;",
            "thumbsContentDy = (nFiles * libraryRowDy) + libraryHeaderDy;",
            "update Bookshelf scroll extent")
    replace(home, "int listPrefetchY = kHomeListRowDy;",
            "int listPrefetchY = libraryRowDy;", "update Bookshelf row prefetch")
    replace(home,
            "Rect rcRow(listX, ptOff.y + (row * kHomeListRowDy), thumbsContentWidth, kHomeListRowDy);",
            "Rect rcRow(listX, ptOff.y + (row * libraryRowDy), thumbsContentWidth, libraryRowDy);",
            "position enlarged Bookshelf rows")
    replace(home,
            "Rect rcThumb(rcRow.x, rcRow.y + ((rcRow.dy - kHomeListThumbDy) / 2), kHomeListThumbDx, kHomeListThumbDy);",
            "Rect rcThumb(rcRow.x, rcRow.y + ((rcRow.dy - libraryThumbDy) / 2), libraryThumbDx, libraryThumbDy);",
            "enlarge Bookshelf cover thumbnails")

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

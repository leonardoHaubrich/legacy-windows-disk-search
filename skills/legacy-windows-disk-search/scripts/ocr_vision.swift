// Apple Vision OCR worker for ocr.py (macOS). Compiled on first use with `swiftc -O` and cached.
//
// Usage: ocr_vision [--langs pt-BR,en-US] [--dpi 200] [--max-pages 0] [--count]
// Reads one file path per line on stdin. For each path it writes TSV rows `path page chars text`
// (escaped like lwds/tsv.py) and then the end marker `#done<TAB>path<TAB>total_pages`.
// Errors are rows too: page 0 for the whole file, the page number for one page; text `ERROR: ...`.
// --count only writes `path<TAB>pages` per input (page count for progress estimates).
import CoreGraphics
import Foundation
import ImageIO
import Vision

let maxSide: CGFloat = 10000

struct Options {
    var langs: [String] = []
    var dpi: CGFloat = 200
    var maxPages = 0
    var countOnly = false
}

func parseOptions() -> Options {
    var opts = Options()
    var args = CommandLine.arguments.dropFirst().makeIterator()
    while let arg = args.next() {
        switch arg {
        case "--langs": opts.langs = (args.next() ?? "").split(separator: ",").map(String.init)
        case "--dpi": opts.dpi = CGFloat(Double(args.next() ?? "") ?? 200)
        case "--max-pages": opts.maxPages = Int(args.next() ?? "") ?? 0
        case "--count": opts.countOnly = true
        default:
            warn("unknown argument \(arg)")
            exit(2)
        }
    }
    return opts
}

func escapeField(_ text: String) -> String {
    var out = ""
    out.reserveCapacity(text.utf8.count)
    for scalar in text.unicodeScalars {
        switch scalar {
        case "\\": out += "\\\\"
        case "\t": out += "\\t"
        case "\n": out += "\\n"
        case "\r": out += "\\r"
        default: out.unicodeScalars.append(scalar)
        }
    }
    return out
}

func writeOut(_ line: String) {
    FileHandle.standardOutput.write(line.data(using: .utf8)!)
}

func emit(_ path: String, _ page: Int, _ text: String) {
    writeOut("\(escapeField(path))\t\(page)\t\(text.unicodeScalars.count)\t\(escapeField(text))\n")
}

func warn(_ message: String) {
    FileHandle.standardError.write("ocr_vision: \(message)\n".data(using: .utf8)!)
}

/// Map wanted tags to ones Vision supports (accurate level): exact match, else the same
/// primary language in another region (pt-PT -> pt-BR); unmatched tags are reported and dropped.
func supportedLanguages(_ wanted: [String]) -> [String] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    let supported = (try? request.supportedRecognitionLanguages()) ?? []
    var kept: [String] = []
    for lang in wanted {
        let primary = lang.split(separator: "-").first.map(String.init)?.lowercased() ?? lang
        let match = supported.first { $0 == lang }
            ?? supported.first { $0.split(separator: "-").first.map(String.init)?.lowercased() == primary }
        guard let tag = match else {
            warn("language \(lang) not supported by Vision here (supported: \(supported.joined(separator: ",")))")
            continue
        }
        if tag != lang { warn("language \(lang) not supported by Vision, using \(tag)") }
        if !kept.contains(tag) { kept.append(tag) }
    }
    if kept.isEmpty && !wanted.isEmpty { warn("no requested language is supported; using Vision's default") }
    return kept
}

func recognize(_ image: CGImage, _ langs: [String]) throws -> String {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    if !langs.isEmpty { request.recognitionLanguages = langs }
    // Raw output: language correction would "fix" words and hide them from fuzzy patterns.
    request.usesLanguageCorrection = false
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    return lines.joined(separator: "\n")
}

/// Render a PDF page to grayscale at dpi, honouring /Rotate and capping the longest side.
func render(_ page: CGPDFPage, dpi: CGFloat) throws -> CGImage {
    let box = page.getBoxRect(.cropBox)
    let angle = ((Int(page.rotationAngle) % 360) + 360) % 360
    let sideways = angle == 90 || angle == 270
    let wPt = sideways ? box.height : box.width, hPt = sideways ? box.width : box.height
    guard wPt > 0, hPt > 0 else { throw NSError(domain: "ocr", code: 1, userInfo: [NSLocalizedDescriptionKey: "empty page box"]) }
    let scale = min(dpi / 72, maxSide / max(wPt, hPt))
    let width = Int(wPt * scale), height = Int(hPt * scale)
    guard let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)
    else { throw NSError(domain: "ocr", code: 2, userInfo: [NSLocalizedDescriptionKey: "cannot allocate \(width)x\(height) bitmap"]) }
    ctx.setFillColor(gray: 1, alpha: 1)
    ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
    ctx.scaleBy(x: scale, y: scale)
    switch angle {
    case 90: ctx.translateBy(x: 0, y: box.width); ctx.rotate(by: -.pi / 2)
    case 180: ctx.translateBy(x: box.width, y: box.height); ctx.rotate(by: .pi)
    case 270: ctx.translateBy(x: box.height, y: 0); ctx.rotate(by: .pi / 2)
    default: break
    }
    ctx.translateBy(x: -box.minX, y: -box.minY)
    ctx.drawPDFPage(page)
    guard let image = ctx.makeImage() else {
        throw NSError(domain: "ocr", code: 3, userInfo: [NSLocalizedDescriptionKey: "render failed"])
    }
    return image
}

func errorText(_ error: Error) -> String {
    return "ERROR: \(error.localizedDescription)"
}

func pageCount(_ path: String) -> Int? {
    let url = URL(fileURLWithPath: path)
    if path.lowercased().hasSuffix(".pdf") {
        return CGPDFDocument(url as CFURL).map { $0.numberOfPages }
    }
    return CGImageSourceCreateWithURL(url as CFURL, nil).map { CGImageSourceGetCount($0) }
}

/// OCR one input; returns the total number of pages in the file (0 when it cannot be opened).
func process(_ path: String, _ opts: Options, _ langs: [String]) -> Int {
    let url = URL(fileURLWithPath: path)
    if path.lowercased().hasSuffix(".pdf") {
        guard let doc = CGPDFDocument(url as CFURL) else { emit(path, 0, "ERROR: cannot open PDF"); return 0 }
        if doc.isEncrypted && !doc.isUnlocked && !doc.unlockWithPassword("") {
            emit(path, 0, "ERROR: encrypted PDF (password required)")
            return doc.numberOfPages
        }
        let total = doc.numberOfPages
        if total == 0 { emit(path, 0, "ERROR: PDF has no pages") }
        let limit = opts.maxPages > 0 ? min(total, opts.maxPages) : total
        for index in stride(from: 1, through: limit, by: 1) {
            autoreleasepool {
                guard let page = doc.page(at: index) else { emit(path, index, "ERROR: cannot read page"); return }
                do { emit(path, index, try recognize(try render(page, dpi: opts.dpi), langs)) }
                catch { emit(path, index, errorText(error)) }
            }
        }
        return total
    }
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil) else {
        emit(path, 0, "ERROR: cannot open image")
        return 0
    }
    let total = CGImageSourceGetCount(source)
    if total == 0 { emit(path, 0, "ERROR: unreadable image") }
    let limit = opts.maxPages > 0 ? min(total, opts.maxPages) : total
    for index in 0..<limit {
        autoreleasepool {
            guard let image = CGImageSourceCreateImageAtIndex(source, index, nil) else {
                emit(path, index + 1, "ERROR: cannot decode frame")
                return
            }
            do { emit(path, index + 1, try recognize(image, langs)) }
            catch { emit(path, index + 1, errorText(error)) }
        }
    }
    return total
}

let opts = parseOptions()
if opts.countOnly {
    while let path = readLine(strippingNewline: true) {
        let count = pageCount(path).map(String.init) ?? ""
        writeOut("\(escapeField(path))\t\(count)\n")
    }
    exit(0)
}
let langs = supportedLanguages(opts.langs)
while let path = readLine(strippingNewline: true) {
    if path.isEmpty { continue }
    let total = autoreleasepool { process(path, opts, langs) }
    writeOut("#done\t\(escapeField(path))\t\(total)\n")
}

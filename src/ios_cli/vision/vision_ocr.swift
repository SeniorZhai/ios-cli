import CoreGraphics
import Foundation
import ImageIO
import Vision

struct OcrObservation: Encodable {
    let text: String
    let confidence: Float
    let norm_x: Double
    let norm_y: Double
    let norm_w: Double
    let norm_h: Double
    let bbox_px: [Int]
    let center_px: [Int]
}

struct OcrOutput: Encodable {
    let image_width: Int
    let image_height: Int
    let observations: [OcrObservation]
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(2)
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    fail("Usage: vision-ocr <image-path> [--lang zh-Hans,en-US]")
}

let imagePath = args[1]
var languages = ["zh-Hans", "en-US"]
var idx = 2
while idx < args.count {
    if args[idx] == "--lang", idx + 1 < args.count {
        languages = args[idx + 1]
            .split(separator: ",")
            .map { String($0).trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
        idx += 2
    } else {
        idx += 1
    }
}

let url = URL(fileURLWithPath: imagePath)
guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
      let cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    fail("Failed to load image at path: \(imagePath)")
}

let width = cgImage.width
let height = cgImage.height

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = languages
request.minimumTextHeight = 0.008

let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
} catch {
    fail("Vision OCR failed: \(error.localizedDescription)")
}

let rawResults = request.results ?? []
var observations: [OcrObservation] = []
observations.reserveCapacity(rawResults.count)

for item in rawResults {
    guard let top = item.topCandidates(1).first else { continue }
    let text = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
    if text.isEmpty { continue }
    let box = item.boundingBox
    let nx = max(0.0, min(1.0, Double(box.origin.x)))
    let ny = max(0.0, min(1.0, 1.0 - Double(box.origin.y + box.size.height)))
    let nw = max(0.0, min(1.0 - nx, Double(box.size.width)))
    let nh = max(0.0, min(1.0 - ny, Double(box.size.height)))

    let x1 = max(0, min(width, Int((nx * Double(width)).rounded())))
    let y1 = max(0, min(height, Int((ny * Double(height)).rounded())))
    let x2 = max(x1, min(width, Int(((nx + nw) * Double(width)).rounded())))
    let y2 = max(y1, min(height, Int(((ny + nh) * Double(height)).rounded())))
    let cx = (x1 + x2) / 2
    let cy = (y1 + y2) / 2

    observations.append(
        OcrObservation(
            text: text,
            confidence: top.confidence,
            norm_x: nx,
            norm_y: ny,
            norm_w: nw,
            norm_h: nh,
            bbox_px: [x1, y1, x2, y2],
            center_px: [cx, cy]
        )
    )
}

let output = OcrOutput(image_width: width, image_height: height, observations: observations)
let encoder = JSONEncoder()
encoder.outputFormatting = [.sortedKeys]
do {
    let data = try encoder.encode(output)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
} catch {
    fail("Failed to encode OCR JSON: \(error.localizedDescription)")
}

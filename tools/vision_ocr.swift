// 本地离线 OCR（macOS Vision 框架）：图片逐行识别 + 视频抽帧识别，结果以 JSON 输出到 stdout
// 由 main.py 首次使用时编译缓存为 temp/vision_ocr，无需联网、无需第三方模型
// 用法：vision_ocr --image <图片路径>
//      vision_ocr --video <视频路径> [--frames N]
import Foundation
import Vision
import ImageIO
import CoreGraphics
import AVFoundation

func emit(_ payload: [String: Any]) {
    let data = (try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])) ?? Data()
    print(String(data: data, encoding: .utf8) ?? "{}")
}

func fail(_ message: String) -> Never {
    emit(["ok": false, "error": message])
    exit(2)
}

// 识别一张图：按视觉顺序（先上下、后左右）排序，方便调用方按「关于本机」逐行取字段
func recognize(_ image: CGImage, orientation: CGImagePropertyOrientation) -> [String] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = true
    let handler = VNImageRequestHandler(cgImage: image, orientation: orientation, options: [:])
    do { try handler.perform([request]) } catch { return [] }
    let results = request.results ?? []
    let ordered = results.sorted { left, right in
        let leftTop = 1 - left.boundingBox.midY
        let rightTop = 1 - right.boundingBox.midY
        if abs(leftTop - rightTop) > 0.02 { return leftTop < rightTop }
        return left.boundingBox.minX < right.boundingBox.minX
    }
    return ordered.compactMap { $0.topCandidates(1).first?.string }
}

func loadImage(_ path: String) -> (CGImage, CGImagePropertyOrientation)? {
    let url = URL(fileURLWithPath: path)
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
    guard let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else { return nil }
    let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any]
    let raw = (props?[kCGImagePropertyOrientation] as? UInt32) ?? 1
    return (image, CGImagePropertyOrientation(rawValue: raw) ?? .up)
}

// 均匀抽帧：手机截图多在视频中段，首尾各留 5% 避开黑屏与封面
func videoFrames(_ path: String, count: Int) -> [(Double, CGImage)] {
    let asset = AVURLAsset(url: URL(fileURLWithPath: path))
    let seconds = CMTimeGetSeconds(asset.duration)
    guard seconds.isFinite, seconds > 0 else { return [] }
    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    generator.maximumSize = CGSize(width: 1920, height: 1920)
    var frames: [(Double, CGImage)] = []
    for index in 0..<max(1, count) {
        let ratio = count <= 1 ? 0.5 : 0.05 + 0.9 * Double(index) / Double(count - 1)
        let moment = CMTime(seconds: seconds * ratio, preferredTimescale: 600)
        if let image = try? generator.copyCGImage(at: moment, actualTime: nil) {
            frames.append((seconds * ratio, image))
        }
    }
    return frames
}

let args = Array(CommandLine.arguments.dropFirst())
var imagePath = ""
var videoPath = ""
var frameCount = 3
var cursor = 0
while cursor < args.count {
    let key = args[cursor]
    let next = cursor + 1 < args.count ? args[cursor + 1] : ""
    switch key {
    case "--image": imagePath = next; cursor += 2
    case "--video": videoPath = next; cursor += 2
    case "--frames": frameCount = Int(next) ?? 3; cursor += 2
    default: cursor += 1
    }
}

if !imagePath.isEmpty {
    guard let (image, orientation) = loadImage(imagePath) else { fail("图片读取失败") }
    emit(["ok": true, "kind": "image", "lines": recognize(image, orientation: orientation)])
    exit(0)
}

if !videoPath.isEmpty {
    let frames = videoFrames(videoPath, count: frameCount)
    if frames.isEmpty { fail("视频抽帧失败") }
    var payload: [[String: Any]] = []
    for (moment, image) in frames {
        payload.append(["time": moment, "lines": recognize(image, orientation: .up)])
    }
    emit(["ok": true, "kind": "video", "frames": payload])
    exit(0)
}

fail("缺少 --image 或 --video 参数")
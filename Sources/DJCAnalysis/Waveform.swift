import DJCDomain
import Accelerate
import AVFoundation
import DJCEnvironment
import Foundation

public enum WaveformAnalyzer {
    /// 파일을 약 1.5초 조각으로 읽으며 계산한다. 곡 전체를 메모리에 올리지 않고(이전: 곡당 최고 약 291MB),
    /// 조각마다 취소를 확인해 곡을 빨리 넘기면 바로 멈춘다.
    public static func analyze(fileAt url: URL, rate: Double = 150) throws -> Waveform {
        let file = try AVAudioFile(forReading: url)
        let format = file.processingFormat
        let sampleRate = format.sampleRate
        let channels = Int(format.channelCount)
        let hop = max(1, Int(sampleRate / rate))
        let chunkFrames = AVAudioFrameCount(hop * 220)
        guard channels > 0, let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: chunkFrames) else {
            throw DJCError.queryFailed(sql: url.path, message: String(ui: "오디오 버퍼를 만들지 못했습니다"))
        }

        // 필터 상태는 조각 사이에 이어진다(vDSP_biquad 지연 배열을 재사용해 조각마다 버퍼 할당을 없앤다).
        let setups: [vDSP_biquad_Setup?] = [
            makeBiquadSetup([.lowPass(200, sampleRate), .lowPass(200, sampleRate)]),
            makeBiquadSetup([.highPass(200, sampleRate), .lowPass(2500, sampleRate)]),
            makeBiquadSetup([.highPass(2500, sampleRate), .highPass(2500, sampleRate)]),
        ]
        defer { for setup in setups { if let setup { vDSP_biquad_DestroySetup(setup) } } }
        var delays = [[Float]](repeating: [Float](repeating: 0, count: 2 * 2 + 2), count: 3)

        let expected = max(16, Int(file.length) / hop + 8)
        var envelopes: [[Float]] = [[], [], []]
        for band in 0..<3 { envelopes[band].reserveCapacity(expected) }
        var pending: [[Float]] = [[], [], []]   // hop보다 짧게 남은 필터 출력
        var totalFrames = 0
        var mono = [Float](repeating: 0, count: Int(chunkFrames))
        var filtered = [Float](repeating: 0, count: Int(chunkFrames))

        while true {
            if Task.isCancelled { throw CancellationError() }
            do {
                try file.read(into: buffer, frameCount: chunkFrames)
            } catch {
                // 파일 끝에서 eofErr(-39)를 돌려주는 디코더가 있다(MP3 길이 추정). 읽은 만큼은 쓴다.
                guard totalFrames > 0 else { throw error }
                break
            }
            let frames = Int(buffer.frameLength)
            guard frames > 0, let data = buffer.floatChannelData else { break }
            totalFrames += frames

            let vFrames = vDSP_Length(frames)
            if channels >= 2 {
                mono.withUnsafeMutableBufferPointer { out in
                    let dst = out.baseAddress!
                    vDSP_vadd(data[0], 1, data[1], 1, dst, 1, vFrames)
                    for ch in 2..<channels {
                        vDSP_vadd(dst, 1, data[ch], 1, dst, 1, vFrames)
                    }
                    // 역수 곱은 나눗셈과 반올림이 달라 파형 바이트가 바뀐다
                    let divisor = Float(channels)
                    for index in 0..<frames { dst[index] /= divisor }
                }
            }

            let hopLen = vDSP_Length(hop)
            mono.withUnsafeBufferPointer { monoBuf in
                let inputPtr = channels == 1 ? UnsafePointer(data[0]) : monoBuf.baseAddress!
                filtered.withUnsafeMutableBufferPointer { filtBuf in
                    let filtPtr = filtBuf.baseAddress!
                    for band in 0..<3 {
                        let sourcePtr: UnsafePointer<Float>
                        if let setup = setups[band] {
                            vDSP_biquad(setup, &delays[band], inputPtr, 1, filtPtr, 1, vFrames)
                            sourcePtr = UnsafePointer(filtPtr)
                        } else {
                            sourcePtr = inputPtr
                        }
                        if pending[band].isEmpty {
                            let whole = frames / hop
                            var rms: Float = 0
                            for i in 0..<whole {
                                vDSP_rmsqv(sourcePtr + i * hop, 1, &rms, hopLen)
                                envelopes[band].append(rms)
                            }
                            let rem = frames - whole * hop
                            if rem > 0 {
                                pending[band].append(contentsOf: UnsafeBufferPointer(start: sourcePtr + whole * hop, count: rem))
                            }
                        } else {
                            pending[band].append(contentsOf: UnsafeBufferPointer(start: sourcePtr, count: frames))
                            let whole = pending[band].count / hop
                            if whole > 0 {
                                pending[band].withUnsafeBufferPointer { pointer in
                                    var rms: Float = 0
                                    for i in 0..<whole {
                                        vDSP_rmsqv(pointer.baseAddress! + i * hop, 1, &rms, hopLen)
                                        envelopes[band].append(rms)
                                    }
                                }
                                pending[band].removeFirst(whole * hop)
                            }
                        }
                    }
                }
            }
            if frames < Int(chunkFrames) { break }
        }

        // 밴드마다 99.5 백분위수를 최대로 잡아 양자화한다(드문 피크가 전체를 납작하게 만들지 않도록).
        func quantize(_ values: [Float]) -> [UInt8] {
            guard !values.isEmpty else { return [] }
            let k = Int(Double(values.count - 1) * 0.995)
            let ceiling = max(FloatSelection.kthSmallest(values, k: k), 1e-6)
            // 연산 순서(값 / 상한 * 255)를 바꾸면 경계 값의 바이트가 달라진다
            return values.map { UInt8(min(255, $0 / ceiling * 255)) }
        }
        return Waveform(rate: sampleRate / Double(hop), duration: Double(totalFrames) / sampleRate,
                        low: quantize(envelopes[0]), mid: quantize(envelopes[1]), high: quantize(envelopes[2]))
    }

    private static func makeBiquadSetup(_ sections: [Biquad]) -> vDSP_biquad_Setup? {
        let coefficients = sections.flatMap(\.coefficients)
        return vDSP_biquad_CreateSetup(coefficients, vDSP_Length(sections.count))
    }

    /// RBJ 쿡북 2차 필터를 직렬로 적용한다.
    static func filter(_ signal: [Float], sections: [Biquad]) -> [Float] {
        let coefficients = sections.flatMap(\.coefficients)
        guard var biquad = vDSP.Biquad(coefficients: coefficients, channelCount: 1,
                                       sectionCount: vDSP_Length(sections.count), ofType: Float.self)
        else { return signal }
        return biquad.apply(input: signal)
    }

    struct Biquad {
        let coefficients: [Double]

        static func lowPass(_ frequency: Double, _ sampleRate: Double, q: Double = 0.7071) -> Biquad {
            let w0 = 2 * .pi * frequency / sampleRate, alpha = sin(w0) / (2 * q), c = cos(w0)
            return normalized(b: [(1 - c) / 2, 1 - c, (1 - c) / 2], a: [1 + alpha, -2 * c, 1 - alpha])
        }

        static func highPass(_ frequency: Double, _ sampleRate: Double, q: Double = 0.7071) -> Biquad {
            let w0 = 2 * .pi * frequency / sampleRate, alpha = sin(w0) / (2 * q), c = cos(w0)
            return normalized(b: [(1 + c) / 2, -(1 + c), (1 + c) / 2], a: [1 + alpha, -2 * c, 1 - alpha])
        }

        /// vDSP 순서: b0, b1, b2, a1, a2 (a0로 정규화)
        static func normalized(b: [Double], a: [Double]) -> Biquad {
            Biquad(coefficients: [b[0] / a[0], b[1] / a[0], b[2] / a[0], a[1] / a[0], a[2] / a[0]])
        }
    }
}

/// O(N) 3-way 퀵셀렉트(중복 값이 많은 무음·클립 배열에서도 선형 시간 보장).
enum FloatSelection {
    static func kthSmallest(_ values: [Float], k: Int) -> Float {
        precondition(!values.isEmpty && k >= 0 && k < values.count)
        var a = values
        var lo = 0, hi = a.count - 1
        while lo < hi {
            let mid = lo + (hi - lo) / 2
            let p0 = a[lo], p1 = a[mid], p2 = a[hi]
            let pivot: Float
            if (p0 <= p1 && p1 <= p2) || (p2 <= p1 && p1 <= p0) { pivot = p1 }
            else if (p1 <= p0 && p0 <= p2) || (p2 <= p0 && p0 <= p1) { pivot = p0 }
            else { pivot = p2 }

            var lt = lo, i = lo, gt = hi
            while i <= gt {
                let v = a[i]
                if v < pivot {
                    a.swapAt(lt, i)
                    lt += 1; i += 1
                } else if v > pivot {
                    a.swapAt(i, gt)
                    gt -= 1
                } else {
                    i += 1
                }
            }
            if k < lt { hi = lt - 1 }
            else if k > gt { lo = gt + 1 }
            else { return pivot }
        }
        return a[lo]
    }
}

/// 파형은 파일 크기·수정 시각 단위로 디스크에 이진 캐시한다(곡당 약 1초 절약, JSON 대비 읽기·쓰기 20~50배·용량 1/4).
public enum WaveformCache {
    /// `DJC_HOME`을 주면 그 아래(#195). 없으면 사용자 폴더의 `waveforms`
    public static var directory: URL { DJCCachePaths.current.waveforms }

    private static let magic: UInt32 = 0x57434A44 // "DJCW" (LE)
    private static let version: UInt32 = 1
    private static let headerSize = 36

    public static func load(fileAt url: URL, key: String, paths: DJCCachePaths = .current) throws -> Waveform {
        let directory = paths.waveforms
        let stem = "\(key)-\(PartAnalyzer.fileStamp(url))"
        let binURL = directory.appending(path: "\(stem).bin")
        if let data = try? Data(contentsOf: binURL), let cached = decodeBinary(data) {
            return cached
        }
        // 기존 JSON 캐시가 남아 있으면 그대로 읽고 이진 형식으로 올려 다음 로드부터 빠르게 쓴다.
        let legacyURL = directory.appending(path: "\(stem).json")
        if let data = try? Data(contentsOf: legacyURL), let cached = try? JSONDecoder().decode(Waveform.self, from: data) {
            try? encodeBinary(cached).write(to: binURL, options: .atomic)
            return cached
        }
        let waveform = try WaveformAnalyzer.analyze(fileAt: url)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try? encodeBinary(waveform).write(to: binURL, options: .atomic)
        return waveform
    }

    static func encodeBinary(_ waveform: Waveform) -> Data {
        var data = Data()
        data.reserveCapacity(headerSize + waveform.low.count + waveform.mid.count + waveform.high.count)
        func append<T>(_ value: T) {
            withUnsafeBytes(of: value) { data.append(contentsOf: $0) }
        }
        append(magic.littleEndian)
        append(version.littleEndian)
        append(waveform.rate.bitPattern.littleEndian)
        append(waveform.duration.bitPattern.littleEndian)
        append(UInt32(waveform.low.count).littleEndian)
        append(UInt32(waveform.mid.count).littleEndian)
        append(UInt32(waveform.high.count).littleEndian)
        data.append(contentsOf: waveform.low)
        data.append(contentsOf: waveform.mid)
        data.append(contentsOf: waveform.high)
        return data
    }

    static func decodeBinary(_ data: Data) -> Waveform? {
        guard data.count >= headerSize else { return nil }
        return data.withUnsafeBytes { raw -> Waveform? in
            guard UInt32(littleEndian: raw.loadUnaligned(fromByteOffset: 0, as: UInt32.self)) == magic,
                  UInt32(littleEndian: raw.loadUnaligned(fromByteOffset: 4, as: UInt32.self)) == version else {
                return nil
            }
            let rate = Double(bitPattern: UInt64(littleEndian: raw.loadUnaligned(fromByteOffset: 8, as: UInt64.self)))
            let duration = Double(bitPattern: UInt64(littleEndian: raw.loadUnaligned(fromByteOffset: 16, as: UInt64.self)))
            // JSON 캐시처럼 NaN·무한대는 받지 않는다(그릴 때 Int 변환에서 멈춘다). 버리면 다시 분석한다.
            guard rate.isFinite, duration.isFinite else { return nil }
            let lowCount = Int(UInt32(littleEndian: raw.loadUnaligned(fromByteOffset: 24, as: UInt32.self)))
            let midCount = Int(UInt32(littleEndian: raw.loadUnaligned(fromByteOffset: 28, as: UInt32.self)))
            let highCount = Int(UInt32(littleEndian: raw.loadUnaligned(fromByteOffset: 32, as: UInt32.self)))
            guard headerSize + lowCount + midCount + highCount == data.count else { return nil }
            let base = raw.baseAddress!.assumingMemoryBound(to: UInt8.self)
            let low = Array(UnsafeBufferPointer(start: base + headerSize, count: lowCount))
            let mid = Array(UnsafeBufferPointer(start: base + headerSize + lowCount, count: midCount))
            let high = Array(UnsafeBufferPointer(start: base + headerSize + lowCount + midCount, count: highCount))
            return Waveform(rate: rate, duration: duration, low: low, mid: mid, high: high)
        }
    }
}

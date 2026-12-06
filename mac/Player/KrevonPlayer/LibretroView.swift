// LibretroView.swift
//
// M-LR-2: Metal renderer for libretro cores.
//
// Layout: a SwiftUI NSViewRepresentable wraps an MTKView. Inside the
// MTKView, on every drawable refresh we
//   1. Call LibretroCore.shared.runFrame() — drives one tick of the
//      core, which may invoke video_refresh + audio_sample_batch +
//      input_poll/input_state.
//   2. Pull LibretroCore.shared.latestFrame and upload it to a
//      MTLTexture (with pixel-format conversion if needed).
//   3. Draw a fullscreen-aspect-fit quad sampling that texture with
//      nearest-neighbor — keeps NES pixels crisp.
//
// Why MTKView and not raw CAMetalLayer + CVDisplayLink: MTKView gives
// us a free 60Hz draw loop, automatic resize handling, and Retina
// drawableSize. M-LR-5 will revisit the timing model if we ever need
// to call retro_run faster/slower than the screen refresh.
//
// Pixel-format note: cores can pick 0RGB1555, XRGB8888, or RGB565.
// We convert all three to BGRA8 in a CPU loop at upload time. NES is
// 256x240 ≈ 61k pixels at 60Hz — trivial CPU load. Faster cores or
// bigger consoles (PSX, etc.) will eventually want a Metal compute
// shader path; not needed for v1.

import SwiftUI
import MetalKit

struct LibretroView: NSViewRepresentable {
    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> MTKView {
        let device = MTLCreateSystemDefaultDevice()
        let view = MTKView(frame: .zero, device: device)
        view.colorPixelFormat = .bgra8Unorm
        view.framebufferOnly = true
        view.clearColor = MTLClearColor(red: 0, green: 0, blue: 0, alpha: 1)
        view.preferredFramesPerSecond = 60
        view.isPaused = false
        view.enableSetNeedsDisplay = false   // continuous drawing
        view.delegate = context.coordinator
        context.coordinator.attach(device: device, view: view)
        return view
    }

    func updateNSView(_ nsView: MTKView, context: Context) {
        // Nothing to push from SwiftUI state — the core drives itself.
    }

    final class Coordinator: NSObject, MTKViewDelegate {
        private var device: MTLDevice?
        private var queue: MTLCommandQueue?
        private var pipeline: MTLRenderPipelineState?
        private var sampler: MTLSamplerState?
        private var texture: MTLTexture?
        private var textureWidth = 0
        private var textureHeight = 0

        // Reusable BGRA8 conversion buffer to avoid per-frame allocs.
        private var conversionBuf = [UInt8]()

        func attach(device: MTLDevice?, view: MTKView) {
            self.device = device
            self.queue = device?.makeCommandQueue()
            buildPipeline()
            buildSampler()
        }

        // MARK: - Pipeline (inline shaders compiled at runtime)

        private func buildPipeline() {
            guard let device = device else { return }
            let src = """
            #include <metal_stdlib>
            using namespace metal;

            struct VertexOut {
                float4 position [[position]];
                float2 uv;
            };

            // Fullscreen quad with aspect-fit scaling done CPU-side.
            // We pass clip-space corners + UVs in via vertex_id.
            constant float2 kQuadPositions[4] = {
                float2(-1, -1), float2( 1, -1),
                float2(-1,  1), float2( 1,  1),
            };
            constant float2 kQuadUVs[4] = {
                float2(0, 1), float2(1, 1),
                float2(0, 0), float2(1, 0),
            };

            vertex VertexOut vs_main(uint vid [[vertex_id]],
                                     constant float4 &xform [[buffer(0)]]) {
                // xform.xy = scale (clip-space half-extent), xform.zw = translation
                float2 p = kQuadPositions[vid] * xform.xy + xform.zw;
                VertexOut o;
                o.position = float4(p, 0, 1);
                o.uv = kQuadUVs[vid];
                return o;
            }

            fragment float4 fs_main(VertexOut in [[stage_in]],
                                    texture2d<float> tex [[texture(0)]],
                                    sampler smp [[sampler(0)]]) {
                return tex.sample(smp, in.uv);
            }
            """
            do {
                let library = try device.makeLibrary(source: src, options: nil)
                let desc = MTLRenderPipelineDescriptor()
                desc.vertexFunction = library.makeFunction(name: "vs_main")
                desc.fragmentFunction = library.makeFunction(name: "fs_main")
                desc.colorAttachments[0].pixelFormat = .bgra8Unorm
                pipeline = try device.makeRenderPipelineState(descriptor: desc)
            } catch {
                NSLog("%@", "[LibretroView] pipeline build failed: \(error)")
            }
        }

        private func buildSampler() {
            guard let device = device else { return }
            let d = MTLSamplerDescriptor()
            d.minFilter = .nearest
            d.magFilter = .nearest
            d.sAddressMode = .clampToEdge
            d.tAddressMode = .clampToEdge
            sampler = device.makeSamplerState(descriptor: d)
        }

        // MARK: - MTKViewDelegate

        func mtkView(_ view: MTKView, drawableSizeWillChange size: CGSize) {
            // No-op. Aspect fit is computed per-frame from drawableSize.
        }

        func draw(in view: MTKView) {
            // The core ticks on its own DispatchSourceTimer (in
            // LibretroCore.startTicker) so audio production doesn't
            // slip with screen refresh. The MTKView is a pure consumer:
            // pull whatever frame is currently latest and render it.
            guard let frame = LibretroCore.shared.latestFrame else {
                clearAndPresent(view)
                return
            }

            // 3. (Re)allocate the texture if the geometry changed.
            ensureTexture(width: frame.width, height: frame.height)
            uploadFrame(frame)

            // 4. Render.
            renderFrame(view: view, srcW: frame.width, srcH: frame.height)
        }

        // MARK: - Texture + upload

        private func ensureTexture(width: Int, height: Int) {
            if texture != nil, textureWidth == width, textureHeight == height { return }
            guard let device = device else { return }
            // First allocation only — geometry rarely changes mid-game,
            // and when it does (some cores switch resolution between
            // splash + gameplay) it's not interesting enough to log
            // every transition.
            if textureWidth == 0 {
                NSLog("%@", "[LibretroView] texture allocated \(width)x\(height)")
            }
            let desc = MTLTextureDescriptor.texture2DDescriptor(
                pixelFormat: .bgra8Unorm,
                width: width,
                height: height,
                mipmapped: false)
            desc.usage = [.shaderRead]
            desc.storageMode = .shared
            texture = device.makeTexture(descriptor: desc)
            textureWidth = width
            textureHeight = height
            conversionBuf = [UInt8](repeating: 0, count: width * height * 4)
        }

        private func uploadFrame(_ frame: LibretroCore.VideoFrame) {
            guard let texture = texture else { return }
            let w = frame.width, h = frame.height, pitch = frame.pitch
            // Convert into conversionBuf (BGRA8). Writes in raster order.
            conversionBuf.withUnsafeMutableBufferPointer { dstBP in
                let dst = dstBP.baseAddress!
                frame.data.withUnsafeBytes { (rawBP: UnsafeRawBufferPointer) in
                    let src = rawBP.bindMemory(to: UInt8.self).baseAddress!
                    switch frame.pixelFormat {
                    case RETRO_PIXEL_FORMAT_XRGB8888:
                        // Source is XRGB8888 little-endian → memory order BGRX.
                        // BGRA8 wants BGRA in memory; alpha=ff. Just copy + force alpha.
                        for y in 0..<h {
                            let s = src.advanced(by: y * pitch)
                            let d = dst.advanced(by: y * w * 4)
                            memcpy(d, s, w * 4)
                            for x in 0..<w {
                                d.advanced(by: x * 4 + 3).pointee = 0xFF
                            }
                        }
                    case RETRO_PIXEL_FORMAT_RGB565:
                        for y in 0..<h {
                            let sRow = UnsafeRawPointer(src.advanced(by: y * pitch)).assumingMemoryBound(to: UInt16.self)
                            let dRow = dst.advanced(by: y * w * 4)
                            for x in 0..<w {
                                let p = sRow[x]
                                let r5 = UInt8((p >> 11) & 0x1F)
                                let g6 = UInt8((p >>  5) & 0x3F)
                                let b5 = UInt8( p        & 0x1F)
                                let r = (r5 << 3) | (r5 >> 2)
                                let g = (g6 << 2) | (g6 >> 4)
                                let b = (b5 << 3) | (b5 >> 2)
                                dRow[x*4 + 0] = b
                                dRow[x*4 + 1] = g
                                dRow[x*4 + 2] = r
                                dRow[x*4 + 3] = 0xFF
                            }
                        }
                    default:
                        // RETRO_PIXEL_FORMAT_0RGB1555 (and unknowns).
                        for y in 0..<h {
                            let sRow = UnsafeRawPointer(src.advanced(by: y * pitch)).assumingMemoryBound(to: UInt16.self)
                            let dRow = dst.advanced(by: y * w * 4)
                            for x in 0..<w {
                                let p = sRow[x]
                                let r5 = UInt8((p >> 10) & 0x1F)
                                let g5 = UInt8((p >>  5) & 0x1F)
                                let b5 = UInt8( p        & 0x1F)
                                let r = (r5 << 3) | (r5 >> 2)
                                let g = (g5 << 3) | (g5 >> 2)
                                let b = (b5 << 3) | (b5 >> 2)
                                dRow[x*4 + 0] = b
                                dRow[x*4 + 1] = g
                                dRow[x*4 + 2] = r
                                dRow[x*4 + 3] = 0xFF
                            }
                        }
                    }
                }
            }
            let region = MTLRegionMake2D(0, 0, w, h)
            conversionBuf.withUnsafeBufferPointer { bp in
                texture.replace(region: region, mipmapLevel: 0,
                                withBytes: bp.baseAddress!,
                                bytesPerRow: w * 4)
            }
        }

        // MARK: - Render

        private func clearAndPresent(_ view: MTKView) {
            guard let queue = queue,
                  let drawable = view.currentDrawable,
                  let rpd = view.currentRenderPassDescriptor,
                  let cmd = queue.makeCommandBuffer(),
                  let enc = cmd.makeRenderCommandEncoder(descriptor: rpd) else { return }
            enc.endEncoding()
            cmd.present(drawable)
            cmd.commit()
        }

        private func renderFrame(view: MTKView, srcW: Int, srcH: Int) {
            guard let queue = queue,
                  let pipeline = pipeline,
                  let texture = texture,
                  let sampler = sampler,
                  let drawable = view.currentDrawable,
                  let rpd = view.currentRenderPassDescriptor,
                  let cmd = queue.makeCommandBuffer(),
                  let enc = cmd.makeRenderCommandEncoder(descriptor: rpd) else { return }

            // Aspect-fit the source frame into the drawable.
            let dstSize = view.drawableSize
            let dstW = max(1.0, Double(dstSize.width))
            let dstH = max(1.0, Double(dstSize.height))
            // Use the core-reported display aspect ratio when present
            // (Mesen reports 8:7-corrected ~1.30 for NES; bsnes reports
            // ~1.333 for SNES). That accounts for non-square pixels so
            // the picture isn't squished narrower than the original.
            // Earlier (v1) we used pixel-square — fine for a screenshot
            // but visibly wrong against a 4:3 station tuned right after.
            // Falls back to pixel-square if the core didn't fill in
            // aspect_ratio (some cores leave it 0).
            var srcAR = Double(srcW) / Double(srcH)
            if let av = LibretroCore.shared.avInfo {
                let coreAR = Double(av.geometry.aspect_ratio)
                if coreAR.isFinite && coreAR > 0 {
                    srcAR = coreAR
                }
            }
            let dstAR = dstW / dstH
            var scaleX = 1.0, scaleY = 1.0
            if srcAR > dstAR {
                // Source is wider — pillarbox vertically (full width).
                scaleX = 1.0
                scaleY = (dstW / srcAR) / dstH
            } else {
                // Source is taller — letterbox horizontally (full height).
                scaleY = 1.0
                scaleX = (dstH * srcAR) / dstW
            }
            // xform: (scaleX, scaleY, txX, txY) in clip space.
            var xform = SIMD4<Float>(Float(scaleX), Float(scaleY), 0, 0)

            enc.setRenderPipelineState(pipeline)
            enc.setVertexBytes(&xform, length: MemoryLayout<SIMD4<Float>>.size, index: 0)
            enc.setFragmentTexture(texture, index: 0)
            enc.setFragmentSamplerState(sampler, index: 0)
            enc.drawPrimitives(type: .triangleStrip, vertexStart: 0, vertexCount: 4)
            enc.endEncoding()
            cmd.present(drawable)
            cmd.commit()
        }
    }
}

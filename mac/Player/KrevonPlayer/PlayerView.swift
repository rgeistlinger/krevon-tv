//
//  PlayerView.swift
//  KrevonPlayer
//
//  SwiftUI host for libmpv's OpenGL video output. mpv renders into an
//  OpenGL framebuffer that we own; the framebuffer IS this NSOpenGLView's
//  default framebuffer (FBO 0). Each draw() pulls the latest frame from
//  mpv via mpv_render_context_render.
//
//  OpenGL on macOS is deprecated but still works on M-series Macs (and
//  is the only backend libmpv supports for our use case besides software).
//  If/when Apple actually removes OpenGL we'd switch to Metal via mpv's
//  software renderer + a Metal shim. For now: OpenGL.
//

import SwiftUI
import AppKit
import OpenGL.GL3

/// NSOpenGLView subclass that hosts mpv's video output. mpv calls our
/// VideoPlayer.shared.renderView?.needsDisplay = true whenever a new
/// frame is ready; AppKit then calls draw() and we ask mpv to paint.
final class PlayerNSView: NSOpenGLView {

    override init?(frame frameRect: NSRect, pixelFormat format: NSOpenGLPixelFormat?) {
        super.init(frame: frameRect, pixelFormat: format)
    }

    override convenience init(frame: NSRect) {
        // Request a Core Profile context — required for mpv's modern
        // GLSL shaders. Without this we get a legacy GL 2.x context
        // which mpv refuses to use.
        let attrs: [NSOpenGLPixelFormatAttribute] = [
            UInt32(NSOpenGLPFAOpenGLProfile), UInt32(NSOpenGLProfileVersion3_2Core),
            UInt32(NSOpenGLPFADoubleBuffer),
            UInt32(NSOpenGLPFAColorSize), 24,
            UInt32(NSOpenGLPFAAlphaSize), 8,
            UInt32(NSOpenGLPFADepthSize), 0,
            UInt32(NSOpenGLPFAAccelerated),
            UInt32(NSOpenGLPFAAllowOfflineRenderers),
            0,
        ]
        let format = NSOpenGLPixelFormat(attributes: attrs)
        self.init(frame: frame, pixelFormat: format)!
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override func prepareOpenGL() {
        super.prepareOpenGL()

        // Enable vsync. Without this we render as fast as possible and
        // burn GPU; with it, draw() is throttled to display refresh.
        var swapInterval: GLint = 1
        openGLContext?.setValues(&swapInterval, for: .swapInterval)

        // Hand ourselves to VideoPlayer so it can attach the mpv render
        // context to this view's OpenGL state.
        DispatchQueue.main.async {
            VideoPlayer.shared.attachRenderContext(to: self)
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        guard let context = openGLContext else { return }
        context.makeCurrentContext()
        CGLLockContext(context.cglContextObj!)
        defer {
            CGLUnlockContext(context.cglContextObj!)
        }

        // Pixel-accurate framebuffer dimensions. NSOpenGLView's bounds
        // are in points; we need pixels for OpenGL framebuffer ops on
        // Retina displays.
        let scale = window?.backingScaleFactor ?? 1.0
        let pxW = Int32(bounds.width * scale)
        let pxH = Int32(bounds.height * scale)

        glClearColor(0, 0, 0, 1)
        glClear(UInt32(GL_COLOR_BUFFER_BIT))

        VideoPlayer.shared.renderFrame(width: pxW, height: pxH)

        context.flushBuffer()
    }

    /// Called when window changes (becomes visible, resizes, etc).
    /// Useful for triggering an initial paint.
    override func reshape() {
        super.reshape()
        needsDisplay = true
    }
}

struct PlayerView: NSViewRepresentable {
    func makeNSView(context: Context) -> PlayerNSView {
        PlayerNSView(frame: .zero)
    }

    func updateNSView(_ nsView: PlayerNSView, context: Context) {
        // mpv lifecycle is owned by VideoPlayer; nothing to do on
        // SwiftUI state changes.
    }
}

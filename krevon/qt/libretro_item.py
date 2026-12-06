"""QQuickFramebufferObject that renders an embedded libretro core's
video output.

Architectural twin of ``krevon/qt/mpv_item.py``: a Qt scene-graph item
whose ``render()`` uploads a frame from a non-Qt source (libretro
core's framebuffer instead of libmpv's GL FBO) into Qt's FBO via
``glTexSubImage2D`` + a textured quad. Lives in the SAME
QQuickWindow as the MpvItem and the WebEngineView — channel-change
between video / web / game is a visibility toggle, no second
window for the WM to misstack.

This module ONLY handles the framebuffer→GL upload. The libretro
core lifecycle (load_core, load_game, run loop, save state) lives
in ``krevon/libretro_core.py``. Audio routing through SDL is in
``krevon/qt/libretro_audio_qt.py`` (M3 of this project). Input from
SDL gamepads is wired in by the tuner via
``LibretroCore.set_input_provider`` once that's available.

Why we don't share libmpv's render context
-------------------------------------------
libretro frames don't go through libmpv at all. The core writes
RGB565 / XRGB8888 / 0RGB1555 framebuffers to its own retro_video_
refresh callback; we capture those bytes (snapshot at callback
time because the C buffer is only valid for the call) and upload
to a streaming GL texture each Qt render tick. mpv has no place
in that pipeline.

GL setup
--------
Created once per render context (in init):
  * One streaming GL texture sized to match the libretro core's
    base resolution + reallocated on resolution change
  * One vertex/index buffer for the textured fullscreen quad
  * One shader program (vertex + fragment) — minimum viable: pass
    through with optional Y-flip

OpenGL Compatibility profile (what Qt picks on Mesa Intel ADL-N)
supports the ES2-style API used here so this should run on every
Qt-supported GPU. Phase 5 ships pure-software upload + draw — GPU
hardware decode tricks come later if needed.
"""
from __future__ import annotations

import ctypes
import logging
import threading
from typing import Optional

from PySide6.QtCore import QObject, Signal, Qt
from PySide6.QtGui import QOpenGLContext
from PySide6.QtOpenGL import (
    QOpenGLBuffer, QOpenGLShader, QOpenGLShaderProgram, QOpenGLTexture,
    QOpenGLVertexArrayObject,
)
from PySide6.QtQuick import QQuickFramebufferObject

from krevon.libretro_core import (
    LibretroCore,
    RETRO_PIXEL_FORMAT_0RGB1555,
    RETRO_PIXEL_FORMAT_XRGB8888,
    RETRO_PIXEL_FORMAT_RGB565,
)

_log = logging.getLogger("Krevon.qt.libretro_item")


# ---------------------------------------------------------------------
# GLSL shaders — minimal pass-through with Y-flip option.
# ---------------------------------------------------------------------

_VERTEX_SHADER = """
#version 130
// DIAGNOSTIC (Hypothesis #3): bypass VBO/attribute pipeline entirely.
// Mesa Intel ADL-N falls back to non-Core profile despite our request,
// so #version 330 core may not behave correctly. #version 130 is
// universal in compat profile and supports in/out + gl_VertexID.
// Hardcode 4 corners of a fullscreen TRIANGLE_STRIP. If red appears
// on screen, our VBO/attribute pipeline was the bug. If still magenta,
// the bug is even deeper (FBO composite, profile mismatch, etc).
out vec2 v_texcoord;
void main() {
    vec2 corners[4] = vec2[4](
        vec2(-1.0, -1.0),
        vec2( 1.0, -1.0),
        vec2(-1.0,  1.0),
        vec2( 1.0,  1.0));
    // UV mapping: tuned empirically against a real NES frame.
    // First attempt was 180-rotated; second attempt fixed Y but
    // mirrored X. This mapping un-mirrors X (keeps the Y-flip from
    // attempt 2 because that produced correct top/bottom).
    vec2 uvs[4] = vec2[4](
        vec2(0.0, 0.0),
        vec2(1.0, 0.0),
        vec2(0.0, 1.0),
        vec2(1.0, 1.0));
    gl_Position = vec4(corners[gl_VertexID], 0.0, 1.0);
    v_texcoord = uvs[gl_VertexID];
}
"""

_FRAGMENT_SHADER = """
#version 130
in vec2 v_texcoord;
uniform sampler2D u_texture;
out vec4 fragColor;
void main() {
    // Force alpha to 1.0. libretro pixel formats produce alpha=0 in
    // their MSB byte (the X in XRGB8888, or no alpha bit in RGB565)
    // and we don't want that propagating to the FBO -- Qt treats the
    // FBO as opaque on screen, but downstream readers / overlay
    // composites would otherwise see a transparent game layer.
    vec3 rgb = texture(u_texture, v_texcoord).rgb;
    fragColor = vec4(rgb, 1.0);
}
"""


# Quad covering the entire FBO (clip-space).
#   pos.x  pos.y   tex.u  tex.v
_QUAD_VERTS = (ctypes.c_float * 16)(
    -1.0, -1.0,    0.0, 0.0,
     1.0, -1.0,    1.0, 0.0,
    -1.0,  1.0,    0.0, 1.0,
     1.0,  1.0,    1.0, 1.0,
)
_QUAD_INDICES = (ctypes.c_ushort * 6)(0, 1, 2, 1, 3, 2)


def _retro_format_to_gl(fmt: int):
    """Map libretro pixel format to (internal_format, format, type)
    suitable for glTexImage2D / glTexSubImage2D in OpenGL Compat."""
    # GL constants — minimal set, hardcoded to avoid a PyOpenGL dep.
    GL_RGB = 0x1907
    GL_RGBA = 0x1908
    GL_BGRA = 0x80E1
    GL_UNSIGNED_BYTE = 0x1401
    GL_UNSIGNED_SHORT_5_6_5 = 0x8363
    GL_UNSIGNED_SHORT_1_5_5_5_REV = 0x8366
    GL_UNSIGNED_INT_8_8_8_8_REV = 0x8367

    if fmt == RETRO_PIXEL_FORMAT_RGB565:
        return GL_RGB, GL_RGB, GL_UNSIGNED_SHORT_5_6_5
    if fmt == RETRO_PIXEL_FORMAT_XRGB8888:
        # libretro's XRGB8888 is little-endian BGRA in memory layout
        return GL_RGBA, GL_BGRA, GL_UNSIGNED_INT_8_8_8_8_REV
    # 0RGB1555 default
    return GL_RGB, GL_RGB, GL_UNSIGNED_SHORT_1_5_5_5_REV


class _LibretroRenderer(QQuickFramebufferObject.Renderer):
    """The render-thread side of LibretroItem. Owns the GL texture +
    shader program. Reads the latest core frame each render tick."""

    def __init__(self, item: "LibretroItem") -> None:
        super().__init__()
        self._item = item
        self._program: Optional[QOpenGLShaderProgram] = None
        self._tex: Optional[QOpenGLTexture] = None
        self._tex_width = 0
        self._tex_height = 0
        self._tex_format = -1
        self._vbo: Optional[QOpenGLBuffer] = None
        self._ibo: Optional[QOpenGLBuffer] = None
        # VAO is REQUIRED in Core profile (which Qt's
        # QQuickFramebufferObject uses regardless of our default
        # surface format request). Without it, glDrawElements
        # returns GL_INVALID_OPERATION (0x0502) and produces no
        # pixels. Verified via glGetError diagnostic 2026-04-26.
        self._vao: Optional[QOpenGLVertexArrayObject] = None
        self._last_frame_id = -1

    # -------- helpers --------

    def _ensure_vao(self) -> bool:
        if self._vao is not None:
            return True
        vao = QOpenGLVertexArrayObject()
        if not vao.create():
            _log.warning("VAO create failed")
            return False
        self._vao = vao
        _log.info("VAO created (required for Core profile draws)")
        return True

    def _ensure_shader(self) -> bool:
        if self._program is not None:
            return True
        prog = QOpenGLShaderProgram()
        if not prog.addShaderFromSourceCode(QOpenGLShader.Vertex, _VERTEX_SHADER):
            _log.warning("vertex shader compile failed: %s", prog.log())
            return False
        if not prog.addShaderFromSourceCode(QOpenGLShader.Fragment, _FRAGMENT_SHADER):
            _log.warning("fragment shader compile failed: %s", prog.log())
            return False
        prog.bindAttributeLocation("a_position", 0)
        prog.bindAttributeLocation("a_texcoord", 1)
        if not prog.link():
            _log.warning("shader program link failed: %s", prog.log())
            return False
        self._program = prog

        # Vertex / index buffers.
        vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
        vbo.create()
        vbo.bind()
        vbo.allocate(bytes(_QUAD_VERTS), ctypes.sizeof(_QUAD_VERTS))
        vbo.release()
        self._vbo = vbo

        ibo = QOpenGLBuffer(QOpenGLBuffer.IndexBuffer)
        ibo.create()
        ibo.bind()
        ibo.allocate(bytes(_QUAD_INDICES), ctypes.sizeof(_QUAD_INDICES))
        ibo.release()
        self._ibo = ibo
        return True

    def _ensure_texture(self, w: int, h: int, fmt: int) -> bool:
        if (self._tex is not None
                and self._tex_width == w
                and self._tex_height == h
                and self._tex_format == fmt):
            return True
        if self._tex is not None:
            try:
                self._tex.destroy()
            except Exception:
                pass
            self._tex = None
        tex = QOpenGLTexture(QOpenGLTexture.Target2D)
        # internalFormat will be set by setSize + setFormat below.
        _internal_gl, _src_fmt, _src_type = _retro_format_to_gl(fmt)
        # Use Qt's pixel format mapping. RGBA8_UNorm covers XRGB8888;
        # RGB565 needs the RGB565 pixel format; 0RGB1555 maps RGB5.
        if fmt == RETRO_PIXEL_FORMAT_RGB565:
            tex.setFormat(QOpenGLTexture.RGB8_UNorm)
        elif fmt == RETRO_PIXEL_FORMAT_XRGB8888:
            tex.setFormat(QOpenGLTexture.RGBA8_UNorm)
        else:
            tex.setFormat(QOpenGLTexture.RGB8_UNorm)
        tex.setSize(w, h)
        tex.setMinificationFilter(QOpenGLTexture.Nearest)
        tex.setMagnificationFilter(QOpenGLTexture.Nearest)
        tex.allocateStorage()
        self._tex = tex
        self._tex_width = w
        self._tex_height = h
        self._tex_format = fmt
        _log.info("LibretroItem texture %dx%d fmt=%d", w, h, fmt)
        return True

    # -------- QQuickFramebufferObject.Renderer overrides --------

    def render(self) -> None:
        # Drive everything off of the libretro core's latest frame.
        try:
            self._render_inner()
        except Exception as e:
            # Surface the exception — Qt will silently swallow
            # exceptions from render() otherwise, leaving us with
            # a black screen and no idea why.
            _log.exception("LibretroItem render() raised: %s", e)

    def _render_inner(self) -> None:
        core = self._item.core
        if core is None:
            return
        frame = core.latest_frame()
        if not frame.data or frame.width <= 0 or frame.height <= 0:
            return
        if not self._ensure_vao():
            return
        if not self._ensure_shader():
            return
        if not self._ensure_texture(frame.width, frame.height,
                                    frame.pixel_format):
            return

        ctx = QOpenGLContext.currentContext()
        if ctx is None:
            _log.warning("render: no current GL context")
            return
        f = ctx.functions()

        # GL state setup. Qt's scene graph may leave any of these in
        # a weird state — explicitly set what we need so the draw
        # call can't be culled / clipped / blended-into-nothing.
        GL_DEPTH_TEST = 0x0B71
        GL_CULL_FACE = 0x0B44
        GL_SCISSOR_TEST = 0x0C11
        GL_BLEND = 0x0BE2
        GL_COLOR_BUFFER_BIT = 0x4000
        f.glDisable(GL_DEPTH_TEST)
        f.glDisable(GL_CULL_FACE)
        f.glDisable(GL_SCISSOR_TEST)
        f.glDisable(GL_BLEND)
        # Clear at full FBO viewport first so the letterbox / pillarbox
        # bars are opaque black. THEN restrict viewport to an aspect-
        # correct sub-rect so the textured quad doesn't stretch to
        # fill 16:9 when the content is 4:3 (most NES / SNES games).
        fbo = self.framebufferObject()
        if fbo is not None:
            sz = fbo.size()
            fbo_w, fbo_h = sz.width(), sz.height()
            f.glViewport(0, 0, fbo_w, fbo_h)
            f.glClearColor(0.0, 0.0, 0.0, 1.0)
            f.glClear(GL_COLOR_BUFFER_BIT)

            # Aspect-correct viewport. libretro reports geometry
            # aspect_ratio; if a core forgets / reports <=0 we fall
            # back to base_width/base_height. NES Nestopia reports
            # 1.333 (4:3) which matches the CRTs these games were
            # designed for.
            content_aspect = 0.0
            try:
                core = self._item.core
                if core is not None:
                    av = core.system_av_info()
                    if av is not None:
                        ar = float(av.geometry.aspect_ratio)
                        if ar > 0.0:
                            content_aspect = ar
                if content_aspect <= 0.0 and frame.height > 0:
                    content_aspect = float(frame.width) / float(frame.height)
            except Exception:
                content_aspect = 4.0 / 3.0
            fbo_aspect = (fbo_w / fbo_h) if fbo_h > 0 else 1.0
            if content_aspect > fbo_aspect:
                # Content wider than FBO → letterbox top/bottom.
                new_h = max(1, int(fbo_w / content_aspect))
                margin_y = (fbo_h - new_h) // 2
                f.glViewport(0, margin_y, fbo_w, new_h)
            else:
                # Content taller (or equal) than FBO → pillarbox sides.
                new_w = max(1, int(fbo_h * content_aspect))
                margin_x = (fbo_w - new_w) // 2
                f.glViewport(margin_x, 0, new_w, fbo_h)

        # Texture upload via raw GL for predictability — PySide6's
        # QOpenGLTexture.setData has overload-resolution fragility
        # with bytes payloads. The QOpenGLTexture allocated storage
        # for us; we just push pixels to texture unit 0.
        GL_TEXTURE_2D = 0x0DE1
        GL_TEXTURE0 = 0x84C0
        GL_RGB = 0x1907
        GL_RGBA = 0x1908
        GL_BGRA = 0x80E1
        GL_UNSIGNED_BYTE = 0x1401
        GL_UNSIGNED_SHORT_5_6_5 = 0x8363
        GL_UNSIGNED_SHORT_1_5_5_5_REV = 0x8366
        GL_UNSIGNED_INT_8_8_8_8_REV = 0x8367
        GL_UNPACK_ALIGNMENT = 0x0CF5
        GL_TRIANGLES = 0x0004
        GL_UNSIGNED_SHORT = 0x1403
        GL_FLOAT = 0x1406

        if frame.pixel_format == RETRO_PIXEL_FORMAT_RGB565:
            gl_format, gl_type = GL_RGB, GL_UNSIGNED_SHORT_5_6_5
        elif frame.pixel_format == RETRO_PIXEL_FORMAT_XRGB8888:
            # libretro XRGB8888 = little-endian BGRA bytes
            gl_format, gl_type = GL_BGRA, GL_UNSIGNED_INT_8_8_8_8_REV
        else:
            gl_format, gl_type = GL_RGB, GL_UNSIGNED_SHORT_1_5_5_5_REV

        f.glActiveTexture(GL_TEXTURE0)
        self._tex.bind(0)
        f.glPixelStorei(GL_UNPACK_ALIGNMENT, 1)

        # Use ctypes buffer for predictable pointer marshalling.
        buf = (ctypes.c_ubyte * len(frame.data)).from_buffer_copy(frame.data)
        f.glTexSubImage2D(
            GL_TEXTURE_2D, 0, 0, 0,
            frame.width, frame.height,
            gl_format, gl_type,
            buf,
        )

        # Draw the textured quad via the gl_VertexID path (no VBO/IBO
        # bound — vertex shader hardcodes the 4 corners and indexes
        # via gl_VertexID). Core-profile drivers still require ANY
        # VAO bound even when we don't put attributes in it; without
        # one, glDrawArrays returns GL_INVALID_OPERATION (0x0502).
        prog = self._program
        prog.bind()
        self._vao.bind()

        GL_TRIANGLE_STRIP = 0x0005
        f.glDrawArrays(GL_TRIANGLE_STRIP, 0, 4)

        self._vao.release()
        self._tex.release(0)
        prog.release()
        self._last_frame_id = frame.frame_id

    def synchronize(self, item) -> None:
        # Sync hook (GUI thread blocked here). Nothing to copy —
        # _item shares the live reference.
        pass


class LibretroItem(QQuickFramebufferObject):
    """QML-instantiable item that hosts a libretro core's video.

    Public surface mirrors MpvItem's style:
      * ``core`` (attribute) — the LibretroCore instance the renderer
        reads frames from. Can be None when no game is loaded.
      * ``frame_swap_signal`` — emitted from libretro's run thread
        when a new frame is ready; drives Qt repaint via
        QueuedConnection.
      * ``set_core(core)`` — attach a fresh LibretroCore (or detach
        with None). Call from GUI thread or marshal via signal.
    """

    frame_swap_signal = Signal()
    # Cross-thread visibility toggle. The tuner runs in a background
    # thread and CANNOT setProperty on QML items directly (Qt rejects
    # cross-thread property writes with "Updates can only be
    # scheduled from GUI thread"). Worker emits this signal; the
    # connected slot runs on the GUI thread (Qt auto-connection
    # becomes Queued across threads) and applies the property.
    request_set_visible = Signal(bool)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.core: Optional[LibretroCore] = None
        self._lock = threading.Lock()
        self.frame_swap_signal.connect(self.update)
        self.request_set_visible.connect(self._on_set_visible)

    def createRenderer(self) -> QQuickFramebufferObject.Renderer:
        return _LibretroRenderer(self)

    def _on_set_visible(self, visible: bool) -> None:
        """GUI-thread slot for the request_set_visible signal."""
        try:
            self.setProperty("visible", bool(visible))
            _log.info("LibretroItem.visible set to %s", visible)
        except Exception as e:
            _log.warning("setVisible raised: %s", e)

    def set_core(self, core: Optional[LibretroCore]) -> None:
        """Attach (or detach) a LibretroCore. The renderer will start
        reading frames from this core on next paint cycle."""
        with self._lock:
            self.core = core
        if core is not None:
            # Hook the run-thread frame production into our update.
            # LibretroCore doesn't expose a direct signal; we poll
            # frame_id in the renderer. Update on a timer would be
            # heavier than rAF; leave for tuner to call .update()
            # via the signal when it knows a frame just came.
            pass
        # Force a repaint so the new content (or blank) shows up.
        self.frame_swap_signal.emit()

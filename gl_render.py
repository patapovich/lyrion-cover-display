"""GPU renderer for the cover display (renderer = gl): vc4 KMS + OpenGL ES 2.

Same pixels as the framebuffer renderer, faster. Every step of the CPU path is
reproduced bit for bit on the GPU:

- pygame.transform.smoothscale: its integer expand (bilinear, X then Y, 8-bit
  temp) and shrink (area average with 16.16 counters) filters, driven by
  per-row/column lookup textures, in exact float arithmetic (all values stay
  below 2^24);
- the PIL saturate (convert("L", matrix) + Image.blend(…, 4.2)): integer rules,
  plus a 256x256 table of how this Pillow rounds the exact luma ties;
- the veil (per-surface alpha blit): a 256-entry table measured from pygame;
- per-pixel-alpha blits (shadow, text, pause): pygame's
  d + (((s - d) * a + s) >> 8).

Only the order of work changes: backdrop, cover, overlays and the panel
rotation are composed on the GPU, and a crossfade blends two composed frames
at the display's frame rate instead of a few CPU frames.

The display goes dark through DRM DPMS on the connector (the fbdev blank and
vcgencmd do not reach the display while this process owns it).

Needs: dtoverlay=vc4-kms-v3d (with enough CMA, e.g. cma-256), libegl1,
libgles2, libegl-mesa0, libgl1-mesa-dri; SDL with the kmsdrm video driver.
"""
import ctypes as C
import os
import time

_DBG = bool(os.environ.get("LCD_GL_DEBUG"))


def _t():
    if _DBG:
        GL.glFinish()
    return time.monotonic()


def mem_available_mb():
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


# A next-track backdrop is computed ahead (prewarm) only above this.
PREWARM_FLOOR_MB = 65

# Below this, building another GPU entry could push the 512 MB Pi into
# reclaim / CMA migration stalls (the whole box freezes, ssh included).
# Exit instead: systemd restarts the service with fresh memory.
MEM_FLOOR_MB = 40


def _log(msg):
    if _DBG:
        print(f"GL {time.strftime('%H:%M:%S')}: {msg} [textures {Texture.live / 1048576:.0f} MB, "
              f"available {mem_available_mb()} MB]", flush=True)

GL = None
SDL = None

TEX2D, RGBA, UBYTE, BGRA = 0x0DE1, 0x1908, 0x1401, 0x80E1
FLOAT, STRIP = 0x1406, 5
FS_T, VS_T = 0x8B30, 0x8B31
FB, COLOR0 = 0x8D40, 0x8CE0
MIN_F, MAG_F, NEAREST = 0x2801, 0x2800, 0x2600
WRAP_S, WRAP_T, CLAMP = 0x2802, 0x2803, 0x812F
UNPACK_ALIGN, PACK_ALIGN = 0x0CF5, 0x0D05
COLOR_BIT = 0x4000


def _load_gl():
    global GL, SDL
    if GL is None:
        GL = C.CDLL("libGLESv2.so.2")
        GL.glGetString.restype = C.c_char_p
        GL.glGetUniformLocation.restype = C.c_int
        GL.glUniform1f.argtypes = [C.c_int, C.c_float]
        GL.glUniform2f.argtypes = [C.c_int, C.c_float, C.c_float]
        GL.glUniform3f.argtypes = [C.c_int, C.c_float, C.c_float, C.c_float]
        GL.glUniform4f.argtypes = [C.c_int] + [C.c_float] * 4
        GL.glUniform1i.argtypes = [C.c_int, C.c_int]
        GL.glClearColor.argtypes = [C.c_float] * 4
        SDL = C.CDLL("libSDL2-2.0.so.0")


# --------------------------------------------------------------------------- #
# textures, programs
# --------------------------------------------------------------------------- #

def _fit_within(w, h, limit):
    """(w', h') scaled down to fit a limit x limit square, aspect kept, or
    None when it already fits. A cover larger than the canvas side cannot be
    scaled on the GPU: the two-pass smoothscale stages (target w, source h)
    in a canvas-sized texture, and a 2160 px cover on a 1536x2048 canvas
    failed every frame (AssertionError (1536, 2160, 1536, 2048)), freezing
    the screen on the previous cover. Covers arrive sized by LMS
    (cover_px), so this is a guard for a source that skipped the resize."""
    if w <= limit and h <= limit:
        return None
    s = limit / max(w, h)
    return max(1, round(w * s)), max(1, round(h * s))


class Texture:
    """An RGBA8 texture. (w, h) is the logical image inside the allocation
    (aw, ah): passes write and read only the logical part, so one allocation
    serves images of any smaller size. Row 0 = image row 0 (top)."""

    live = 0              # bytes of our textures (log: what the GPU memory is spent on)

    def __init__(self, aw, ah, data=None, fmt=RGBA):
        self.aw, self.ah = aw, ah
        self.w, self.h = aw, ah
        Texture.live += aw * ah * 4
        t = C.c_uint()
        GL.glGenTextures(1, C.byref(t))
        self.id = t.value
        GL.glBindTexture(TEX2D, self.id)
        for k, val in ((MIN_F, NEAREST), (MAG_F, NEAREST), (WRAP_S, CLAMP), (WRAP_T, CLAMP)):
            GL.glTexParameteri(TEX2D, k, val)
        GL.glTexImage2D(TEX2D, 0, fmt, aw, ah, 0, fmt, UBYTE, data)
        self._fbo = None

    def size(self, w, h):
        assert w <= self.aw and h <= self.ah, (w, h, self.aw, self.ah)
        self.w, self.h = w, h
        return self

    def upload_surface(self, surf, alpha=False):
        """Write a 32-bit pygame surface (bytes B,G,R,X or B,G,R,A) at (0, 0)."""
        w, h = surf.get_size()
        want = (0xFF0000, 0xFF00, 0xFF, 0xFF000000) if alpha else (0xFF0000, 0xFF00, 0xFF)
        masks = surf.get_masks() if alpha else surf.get_masks()[:3]
        if surf.get_bitsize() != 32 or tuple(masks) != want or surf.get_pitch() != w * 4:
            import pygame
            tmp = (pygame.Surface((w, h), pygame.SRCALPHA, 32) if alpha
                   else pygame.Surface((w, h), 0, 32, (0xFF0000, 0xFF00, 0xFF, 0)))
            if alpha:
                tmp.fill((0, 0, 0, 0))
                tmp.blit(surf, (0, 0), special_flags=pygame.BLEND_RGBA_ADD)
            else:
                tmp.blit(surf, (0, 0))
            surf = tmp
        self.size(w, h)
        GL.glBindTexture(TEX2D, self.id)
        # In bands of rows: vc4 stages each upload through a linear buffer of
        # its size (and replaces a busy texture written whole), so one big
        # call costs a transient frame-sized GPU allocation.
        band = 128
        with memoryview(surf.get_view("0")) as buf:
            for y in range(0, h, band):
                bh = min(band, h - y)
                part = (C.c_char * (w * 4 * bh)).from_buffer_copy(buf[y * w * 4:(y + bh) * w * 4])
                GL.glTexSubImage2D(TEX2D, 0, 0, y, w, bh, BGRA, UBYTE, part)
        return self

    @classmethod
    def from_surface(cls, surf, alpha=False):
        w, h = surf.get_size()
        t = cls(w, h)
        return t.upload_surface(surf, alpha)

    def target(self):
        if self._fbo is None:
            f = C.c_uint()
            GL.glGenFramebuffers(1, C.byref(f))
            self._fbo = f.value
            GL.glBindFramebuffer(FB, self._fbo)
            GL.glFramebufferTexture2D(FB, COLOR0, TEX2D, self.id, 0)
            st = GL.glCheckFramebufferStatus(FB)
            if st != 0x8CD5:
                raise RuntimeError(f"FBO incomplete {st:#x} ({self.aw}x{self.ah})")
        GL.glBindFramebuffer(FB, self._fbo)
        GL.glViewport(0, 0, self.w, self.h)
        return self

    def read(self):
        """RGBA bytes of the logical image, rows top first (tests)."""
        self.target()
        GL.glPixelStorei(PACK_ALIGN, 1)
        out = (C.c_ubyte * (self.w * self.h * 4))()
        GL.glReadPixels(0, 0, self.w, self.h, RGBA, UBYTE, out)
        return bytes(out)

    def delete(self):
        if self._fbo:
            GL.glDeleteFramebuffers(1, C.byref(C.c_uint(self._fbo)))
            self._fbo = None
        if self.id:
            GL.glDeleteTextures(1, C.byref(C.c_uint(self.id)))
            self.id = 0
            Texture.live -= self.aw * self.ah * 4


VS = b"""attribute vec2 pos; varying vec2 v;
void main(){ gl_Position = vec4(pos, 0.0, 1.0); v = pos * 0.5 + 0.5; }"""
_QUAD = (C.c_float * 8)(-1, -1, 1, -1, -1, 1, 1, 1)


def _shader(kind, src):
    sh = GL.glCreateShader(kind)
    p = C.c_char_p(src)
    GL.glShaderSource(sh, 1, C.byref(p), None)
    GL.glCompileShader(sh)
    ok = C.c_int()
    GL.glGetShaderiv(sh, 0x8B81, C.byref(ok))
    if not ok.value:
        log = C.create_string_buffer(4096)
        GL.glGetShaderInfoLog(sh, 4096, None, log)
        raise RuntimeError("shader: " + log.value.decode())
    return sh


class Program:
    def __init__(self, fs_src):
        self.p = GL.glCreateProgram()
        GL.glAttachShader(self.p, _shader(VS_T, VS))
        GL.glAttachShader(self.p, _shader(FS_T, fs_src))
        GL.glBindAttribLocation(self.p, 0, b"pos")
        GL.glLinkProgram(self.p)
        ok = C.c_int()
        GL.glGetProgramiv(self.p, 0x8B82, C.byref(ok))
        if not ok.value:
            log = C.create_string_buffer(4096)
            GL.glGetProgramInfoLog(self.p, 4096, None, log)
            raise RuntimeError("program: " + log.value.decode())
        self._loc = {}

    def loc(self, name):
        v = self._loc.get(name)
        if v is None:
            v = self._loc[name] = GL.glGetUniformLocation(self.p, name.encode())
        return v

    def use(self, **u):
        GL.glUseProgram(self.p)
        unit = 0
        for name, val in u.items():
            loc = self.loc(name)
            if isinstance(val, Texture):
                GL.glActiveTexture(0x84C0 + unit)
                GL.glBindTexture(TEX2D, val.id)
                GL.glUniform1i(loc, unit)
                unit += 1
            elif isinstance(val, tuple):
                fn = {2: GL.glUniform2f, 3: GL.glUniform3f, 4: GL.glUniform4f}[len(val)]
                fn(loc, *map(float, val))
            else:
                GL.glUniform1f(loc, float(val))
        GL.glActiveTexture(0x84C0)

    @staticmethod
    def draw():
        GL.glVertexAttribPointer(0, 2, FLOAT, 0, 0, C.cast(_QUAD, C.c_void_p))
        GL.glEnableVertexAttribArray(0)
        GL.glDrawArrays(STRIP, 0, 4)


# --------------------------------------------------------------------------- #
# shaders (byte values are carried as exact floats 0..255)
# --------------------------------------------------------------------------- #

_B = """precision highp float;
vec4 bytes_of(vec4 c){ return floor(c * 255.0 + 0.5); }
vec4 out_of(vec4 b){ return (b + 0.25) / 255.0; }
vec4 texel(sampler2D t, vec2 ij, vec2 asize){ return bytes_of(texture2D(t, (ij + 0.5) / asize)); }
"""

# pygame filter_expand_X/Y_ONLYC: out = (a*m0 + b*m1) >> 16, a/b = src[idx0],
# src[idx0+1], per-output idx0/m1 from the lut (lo/hi bytes). Optional PIL
# saturate(4.2) of the 8-bit result (the backdrop's crop-fill pass).
FS_EXPAND = (_B + """
uniform sampler2D src; uniform vec2 asize; uniform sampler2D lut; uniform float n;
uniform float axis; uniform float sat; uniform sampler2D ties;
float pil_luma(vec3 c){
  float S = 213.0 * c.r + 715.0 * c.g + 72.0 * c.b;
  float q = floor((S + 500.0) / 1000.0 + 0.0005);
  if (S + 500.0 - q * 1000.0 == 0.0) {           // exact tie: Pillow's float rounding, from the table
    float tb = bytes_of(texture2D(ties, (c.rg + 0.5) / 256.0)).r;
    float slot = floor((c.b + 0.5) / 125.0);
    float bit = mod(floor(tb / (slot < 0.5 ? 1.0 : slot < 1.5 ? 2.0 : 4.0) + 0.25), 2.0);
    q -= 1.0 - bit;
  }
  return min(q, 255.0);
}
float pil_blend1(float L, float c){                // CLIP(trunc(L + 4.2f*(c-L)))
  float k = c - L;
  float q2 = 10.0 * L + 42.0 * k;
  float t = floor(q2 / 10.0 + 0.05);
  if (q2 - 10.0 * t == 0.0 && k > 0.0) {           // just below n = t: float lifts it to n?
    float m = floor(k / 5.0 + 0.5);
    float n1 = t - 1.0;
    float thr = n1 >= 128.0 ? 8.0 : n1 >= 64.0 ? 4.0 : n1 >= 32.0 ? 2.0 : n1 >= 16.0 ? 1.0 : 0.0;
    t = m <= thr ? t : t - 1.0;
  }
  return clamp(t, 0.0, 255.0);
}
void main(){
  vec2 p = floor(gl_FragCoord.xy);
  float i = axis < 0.5 ? p.x : p.y;
  vec4 l = bytes_of(texture2D(lut, vec2((i + 0.5) / n, 0.5)));
  float i0 = l.r + l.g * 256.0;
  float m1 = l.b + l.a * 256.0;
  vec2 a = axis < 0.5 ? vec2(i0, p.y) : vec2(p.x, i0);
  vec2 b = axis < 0.5 ? vec2(i0 + 1.0, p.y) : vec2(p.x, i0 + 1.0);
  vec4 v = floor((texel(src, a, asize) * (65536.0 - m1) + texel(src, b, asize) * m1) / 65536.0);
  if (sat > 0.0) {
    float L = pil_luma(v.rgb);
    v.rgb = vec3(pil_blend1(L, v.r), pil_blend1(L, v.g), pil_blend1(L, v.b));
  }
  v.a = 255.0;
  gl_FragColor = out_of(v);
}
""").encode()

# pygame filter_shrink_X/Y_ONLYC (area average): per output j the lut gives
# f0 (first whole pixel), the carry fraction of pixel f0-1, nf whole pixels
# and the boundary weight bc of pixel f0+nf; out = (acc * xrecip) >> 16.
FS_SHRINK = (_B + """
uniform sampler2D src; uniform vec2 asize; uniform sampler2D lut; uniform float n;
uniform float axis; uniform float xrecip;
vec4 px(float i, float o){ return texel(src, axis < 0.5 ? vec2(i, o) : vec2(o, i), asize); }
void main(){
  vec2 p = floor(gl_FragCoord.xy);
  float j = axis < 0.5 ? p.x : p.y;
  float o = axis < 0.5 ? p.y : p.x;
  vec4 t0 = bytes_of(texture2D(lut, vec2((2.0 * j + 0.5) / (2.0 * n), 0.5)));
  vec4 t1 = bytes_of(texture2D(lut, vec2((2.0 * j + 1.5) / (2.0 * n), 0.5)));
  float f0 = t0.r + t0.g * 256.0;
  float nf = t1.r;
  vec4 acc = floor(px(f0 - 1.0, o) * (t0.b + t0.a * 256.0) / 65536.0);
  for (int i = 0; i < 128; i++) acc += px(f0 + float(i), o) * step(float(i) + 0.5, nf);
  acc += floor(px(f0 + nf, o) * (t1.g + t1.b * 256.0 + 1.0) / 65536.0);
  vec4 ah = floor(acc / 256.0);                    // (acc * xrecip) >> 16, exact
  vec4 P = ah * xrecip;
  vec4 Ph = floor(P / 256.0);
  vec4 q = mod(Ph + floor(((P - Ph * 256.0) * 256.0 + (acc - ah * 256.0) * xrecip) / 65536.0), 256.0);
  q.a = 255.0;
  gl_FragColor = out_of(q);
}
""").encode()

FS_LUT3 = (_B + """
uniform sampler2D src; uniform vec2 asize; uniform sampler2D lut;
float L(float c){ return bytes_of(texture2D(lut, vec2((c + 0.5) / 256.0, 0.5))).r; }
void main(){
  vec4 c = texel(src, floor(gl_FragCoord.xy), asize);
  gl_FragColor = out_of(vec4(L(c.r), L(c.g), L(c.b), 255.0));
}
""").encode()

# Screen pixel S (row 0 = top) -> the canvas pixel shown there, for the
# panel rotation (cfg.rotate; pygame's rotate in Display._blit_to_fb).
_ROT = """
uniform vec2 screen; uniform float rot; uniform vec2 canvas;
vec2 to_canvas(vec2 S){
  if (rot < 45.0) return S;
  if (rot < 135.0) return vec2(S.y, canvas.y - 1.0 - S.x);
  if (rot < 225.0) return canvas - 1.0 - S;
  return vec2(canvas.x - 1.0 - S.y, S.x);
}
"""

# One frame: bg -> cover -> shadow rows -> wash rows -> text -> pause, each
# blend exactly pygame's per-pixel-alpha blit. Written in SCREEN orientation
# (each fragment evaluates the canvas pixel the panel shows there), so the
# per-frame present / crossfade is a plain copy / blend.
FS_COMPOSE = (_B + _ROT + """
uniform sampler2D bg; uniform sampler2D cover; uniform vec2 cover_asize; uniform vec4 cover_rect;
uniform float has_cover;
uniform sampler2D shadow; uniform float shadow_y0; uniform float shadow_h;
uniform sampler2D wash; uniform float wash_y0; uniform float wash_h;
uniform sampler2D ov; uniform vec2 ov_asize; uniform float ov_y0; uniform vec2 ov_size;
uniform float text_alpha;
uniform sampler2D pz; uniform vec2 pz_asize; uniform vec4 pz_rect; uniform float pause_on;
uniform vec3 bar_col;
float bl(float d, float s, float a){ return d + floor(((s - d) * a + s) / 256.0); }
vec3 blend3(vec3 d, vec3 s, float a){ return vec3(bl(d.r, s.r, a), bl(d.g, s.g, a), bl(d.b, s.b, a)); }
float rowa(sampler2D t, float y, float h){ return bytes_of(texture2D(t, vec2((y + 0.5) / h, 0.5))).r; }
void main(){
  vec2 p = to_canvas(floor(gl_FragCoord.xy));
  vec3 c = texel(bg, p, canvas).rgb;
  if (has_cover > 0.5) {
    vec2 q = p - cover_rect.xy;
    if (q.x >= 0.0 && q.y >= 0.0 && q.x < cover_rect.z && q.y < cover_rect.w)
      c = texel(cover, q, cover_asize).rgb;
    float sy = p.y - shadow_y0;
    if (sy >= 0.0 && sy < shadow_h) c = blend3(c, vec3(0.0), rowa(shadow, sy, shadow_h));
  }
  float wy = p.y - wash_y0;
  if (wy >= 0.0 && wy < wash_h) c = blend3(c, vec3(0.0), rowa(wash, wy, wash_h));
  if (text_alpha > 0.0) {
    float oy = p.y - ov_y0;
    if (oy >= 0.0 && oy < ov_size.y) {
      vec4 s = texel(ov, vec2(p.x, oy), ov_asize);
      float a = s.a;
      if (text_alpha < 255.0) {      // ov.fill((255,255,255,ta), BLEND_RGBA_MULT): (d * s) >> 8
        s.rgb = floor(s.rgb * 255.0 / 256.0);
        a = floor(a * text_alpha / 256.0);
      }
      c = blend3(c, s.rgb, a);
    }
  }
  if (pause_on > 0.5) {
    c = blend3(c, vec3(0.0), 130.0);
    vec2 q = p - pz_rect.xy;
    if (q.x >= 0.0 && q.y >= 0.0 && q.x < pz_rect.z && q.y < pz_rect.w) {
      vec4 m = texel(pz, q, pz_asize);
      c = blend3(c, vec3(0.0), m.r);
      if (m.g > 127.0) c = bar_col;
    }
  }
  gl_FragColor = out_of(vec4(c, 255.0));
}
""").encode()

# Screen-oriented frame -> the window (whose rows run bottom-up); k > 0 blends
# in a second frame (crossfade). Uses the varying, not gl_FragCoord: vc4 puts
# the window buffer's gl_FragCoord.y one row off.
FS_PRESENT = (_B + """
uniform sampler2D a; uniform vec2 a_asize; uniform sampler2D b; uniform vec2 b_asize;
uniform float k; uniform vec2 screen; uniform vec4 frect; varying vec2 v;
// frect: the screen rectangle that differs between a and b (x, y, w, h);
// outside it the frames are equal, so one fetch of b is enough.
void main(){
  vec2 f = floor(v * screen);
  vec2 S = vec2(f.x, screen.y - 1.0 - f.y);
  vec2 q = S - frect.xy;
  S += 0.5;
  if (k <= 0.0) { gl_FragColor = texture2D(a, S / a_asize); return; }
  vec4 B = texture2D(b, S / b_asize);
  if (q.x >= 0.0 && q.y >= 0.0 && q.x < frect.z && q.y < frect.w)
    gl_FragColor = mix(texture2D(a, S / a_asize), B, k);
  else
    gl_FragColor = B;
}
""").encode()

# Canvas-oriented image (a CPU status screen) -> screen orientation (FBO).
FS_ROTATE = (_B + _ROT + """
uniform sampler2D src; uniform vec2 asize;
void main(){
  gl_FragColor = out_of(texel(src, to_canvas(floor(gl_FragCoord.xy)), asize));
}
""").encode()


def _bytes_tex(w, h, b):
    buf = (C.c_char * len(b)).from_buffer_copy(bytes(b))
    return Texture(w, h, buf)


def _expand_lut(src, dst, start, count):
    b = bytearray(count * 4)
    for k in range(count):
        i = start + k
        idx0 = i * (src - 1) // dst
        m1 = 0x10000 * ((i * (src - 1)) % dst) // dst
        b[4 * k:4 * k + 4] = bytes((idx0 & 255, idx0 >> 8, m1 & 255, m1 >> 8))
    return _bytes_tex(count, 1, b)


def _shrink_lut(src, dst):
    rows, xrecip = _shrink_rows(src, dst)
    b = bytearray()
    for f0, cfrac, nf, bc in rows:
        b += bytes((f0 & 255, f0 >> 8, cfrac & 255, cfrac >> 8, nf, (bc - 1) & 255, (bc - 1) >> 8, 0))
    return _bytes_tex(2 * dst, 1, b), xrecip


def _shrink_rows(src, dst):
    """pygame filter_shrink as per-output rows: (f0 first whole pixel, carry
    fraction of pixel f0-1, nf whole pixels, boundary weight of f0+nf)."""
    xspace = 0x10000 * src // dst
    xrecip = (1 << 32) // xspace
    rows = []
    xc, f0, cfrac, nf = xspace, 0, 0, 0
    for x in range(src):
        if xc > 0x10000:
            nf += 1
            xc -= 0x10000
        else:
            if nf >= 128:
                raise ValueError("shrink ratio too large for the GPU path")
            rows.append((f0, cfrac, nf, xc))
            xfrac = 0x10000 - xc
            f0, cfrac, nf = x + 1, xfrac, 0
            xc = xspace - xfrac
    if len(rows) != dst:
        raise ValueError("shrink lut length")
    return rows, xrecip


def _tie_table():
    """Bit s of [g][r]: this Pillow rounds the exact luma tie with b in slot
    s (b div 125) up. Built from the installed Pillow itself."""
    from PIL import Image
    ties, where = [], []
    for g in range(256):
        for r in range(256):
            t = (500 - 213 * r - 715 * g) % 1000
            if t % 8:
                continue
            b0 = (t // 8) * 14 % 125            # 72b = 8*9b and 9*14 = 1 (mod 125)
            for b in (b0, b0 + 125, b0 + 250):
                if b < 256:
                    ties.append((r, g, b))
                    where.append((g * 256 + r, b // 125, (213 * r + 715 * g + 72 * b + 500) // 1000))
    img = Image.frombytes("RGB", (len(ties), 1), bytes(v for t in ties for v in t))
    lum = img.convert("L", (0.213, 0.715, 0.072, 0)).tobytes()
    rgba = bytearray(65536 * 4)
    for i, (pos, slot, up) in enumerate(where):
        if lum[i] == min(up, 255):
            rgba[4 * pos] |= 1 << slot
    return _bytes_tex(256, 256, rgba)


class Pipeline:
    """GPU passes. Intermediates ping-pong between the two textures in
    `scratch`, set by the caller: no allocations of their own (the Pi has
    512 MB for everything, GPU buffers included)."""

    def __init__(self, cw, ch):
        self.cw, self.ch = cw, ch
        self.p_expand = Program(FS_EXPAND)
        self.p_shrink = Program(FS_SHRINK)
        self.p_lut3 = Program(FS_LUT3)
        self.p_compose = Program(FS_COMPOSE)
        self.p_present = Program(FS_PRESENT)
        self.p_rotate = Program(FS_ROTATE)
        self.ties = _tie_table()
        self.dummy = _bytes_tex(1, 1, bytes(4))
        self.scratch = [None, None]

    def _other(self, t):
        return self.scratch[1] if t is self.scratch[0] else self.scratch[0]

    def _pass_out(self, src, w, h, out):
        dst = out if out is not None else self._other(src)
        assert dst is not src
        return dst.size(w, h).target()

    def expand(self, src, axis, dst_total, start, count, out=None, sat=0.0):
        n_src = src.w if axis == 0 else src.h
        lut = _expand_lut(n_src, dst_total, start, count)
        w, h = (count, src.h) if axis == 0 else (src.w, count)
        dst = self._pass_out(src, w, h, out)
        self.p_expand.use(src=src, asize=(src.aw, src.ah), lut=lut, n=count, axis=axis,
                          sat=sat, ties=self.ties)
        Program.draw()
        lut.delete()
        return dst

    def shrink(self, src, axis, dst_n, out=None):
        n_src = src.w if axis == 0 else src.h
        lut, xrecip = _shrink_lut(n_src, dst_n)
        w, h = (dst_n, src.h) if axis == 0 else (src.w, dst_n)
        dst = self._pass_out(src, w, h, out)
        self.p_shrink.use(src=src, asize=(src.aw, src.ah), lut=lut, n=dst_n, axis=axis,
                          xrecip=xrecip)
        Program.draw()
        lut.delete()
        return dst

    def smoothscale(self, src, dw, dh, crop=None, sat=0.0, out=None):
        """pygame.transform.smoothscale(src, (dw, dh)) (X then Y), cropped to
        crop=(x, y, w, h) on expanded axes, PIL-saturated after a Y expand.
        The result is in `out` or in a scratch texture."""
        x0, y0, cw, ch = crop or (0, 0, dw, dh)
        cur = src
        last_x = dh == src.h
        if dw > src.w:
            cur = self.expand(cur, 0, dw, x0, cw, out=out if last_x else None)
        elif dw < src.w:
            if (x0, cw) != (0, dw):
                raise ValueError("crop on a shrunk axis")
            cur = self.shrink(cur, 0, dw, out=out if last_x else None)
        elif (x0, cw) != (0, dw):
            raise ValueError("crop on an unscaled axis")
        if dh > src.h:
            return self.expand(cur, 1, dh, y0, ch, out=out, sat=sat)
        if sat:
            raise ValueError("saturate needs a Y expand")
        if dh < src.h:
            if (y0, ch) != (0, dh):
                raise ValueError("crop on a shrunk axis")
            return self.shrink(cur, 1, dh, out=out)
        if (y0, ch) != (0, dh):
            raise ValueError("crop on an unscaled axis")
        if cur is src and out is not None:          # same size: plain copy
            return self.copy(src, out)
        return cur

    def copy(self, src, out):
        dst = out.size(src.w, src.h).target()
        self.p_expand.use(src=src, asize=(src.aw, src.ah), lut=self._ident_lut(src.w),
                          n=src.w, axis=0, sat=0.0, ties=self.ties)
        Program.draw()
        return dst

    def _ident_lut(self, n):
        lut = getattr(self, "_idl", {}).get(n)
        if lut is None:
            b = bytearray(n * 4)
            for i in range(n):
                b[4 * i:4 * i + 2] = bytes((i & 255, i >> 8))
            lut = _bytes_tex(n, 1, b)
            self.__dict__.setdefault("_idl", {})[n] = lut
        return lut

    def lut3(self, src, lut, out):
        dst = out.size(src.w, src.h).target()
        self.p_lut3.use(src=src, asize=(src.aw, src.ah), lut=lut)
        Program.draw()
        return dst

    def compose(self, out, screen, rot, **u):
        out.size(*screen).target()
        self.p_compose.use(screen=screen, rot=rot, canvas=(self.cw, self.ch), **u)
        Program.draw()
        return out

    def rotate(self, src, out, screen, rot):
        out.size(*screen).target()
        self.p_rotate.use(src=src, asize=(src.aw, src.ah), screen=screen, rot=rot,
                          canvas=(self.cw, self.ch))
        Program.draw()
        return out

    def present(self, a, screen, b=None, k=0.0, frect=None):
        GL.glBindFramebuffer(FB, 0)
        GL.glViewport(0, 0, screen[0], screen[1])
        b = b or a
        self.p_present.use(a=a, a_asize=(a.aw, a.ah), b=b, b_asize=(b.aw, b.ah),
                           k=k if b is not a else 0.0, screen=screen,
                           frect=frect or (0, 0, screen[0], screen[1]))
        Program.draw()


# --------------------------------------------------------------------------- #
# DRM DPMS through SDL's own DRM fd (we are the DRM master while running)
# --------------------------------------------------------------------------- #

class _DrmModeRes(C.Structure):
    _fields_ = [("count_fbs", C.c_int), ("fbs", C.POINTER(C.c_uint32)),
                ("count_crtcs", C.c_int), ("crtcs", C.POINTER(C.c_uint32)),
                ("count_connectors", C.c_int), ("connectors", C.POINTER(C.c_uint32)),
                ("count_encoders", C.c_int), ("encoders", C.POINTER(C.c_uint32)),
                ("min_width", C.c_uint32), ("max_width", C.c_uint32),
                ("min_height", C.c_uint32), ("max_height", C.c_uint32)]


class _DrmModeConnector(C.Structure):
    _fields_ = [("connector_id", C.c_uint32), ("encoder_id", C.c_uint32),
                ("connector_type", C.c_uint32), ("connector_type_id", C.c_uint32),
                ("connection", C.c_int), ("mmWidth", C.c_uint32), ("mmHeight", C.c_uint32),
                ("subpixel", C.c_int), ("count_modes", C.c_int), ("modes", C.c_void_p),
                ("count_props", C.c_int), ("props", C.POINTER(C.c_uint32)),
                ("prop_values", C.POINTER(C.c_uint64)),
                ("count_encoders", C.c_int), ("encoders", C.POINTER(C.c_uint32))]


class _DrmModeProperty(C.Structure):
    _fields_ = [("prop_id", C.c_uint32), ("flags", C.c_uint32), ("name", C.c_char * 32)]


class _SysWMInfo(C.Structure):
    _fields_ = [("major", C.c_uint8), ("minor", C.c_uint8), ("patch", C.c_uint8),
                ("subsystem", C.c_int), ("dev_index", C.c_int), ("drm_fd", C.c_int),
                ("gbm_dev", C.c_void_p), ("pad", C.c_uint8 * 48)]


SDL_SYSWM_KMSDRM = 13
DPMS_ON, DPMS_OFF = 0, 3


class Dpms:
    def __init__(self):
        drm = C.CDLL("libdrm.so.2")
        drm.drmModeGetResources.restype = C.POINTER(_DrmModeRes)
        drm.drmModeGetConnector.restype = C.POINTER(_DrmModeConnector)
        drm.drmModeGetConnector.argtypes = [C.c_int, C.c_uint32]
        drm.drmModeGetProperty.restype = C.POINTER(_DrmModeProperty)
        drm.drmModeGetProperty.argtypes = [C.c_int, C.c_uint32]
        drm.drmModeConnectorSetProperty.argtypes = [C.c_int, C.c_uint32, C.c_uint32, C.c_uint64]
        self.drm = drm
        SDL.SDL_GL_GetCurrentWindow.restype = C.c_void_p
        SDL.SDL_GetWindowWMInfo.argtypes = [C.c_void_p, C.POINTER(_SysWMInfo)]
        info = _SysWMInfo()
        SDL.SDL_GetVersion(C.byref(info))          # fills major/minor/patch
        if not SDL.SDL_GetWindowWMInfo(SDL.SDL_GL_GetCurrentWindow(), C.byref(info)):
            raise RuntimeError("SDL_GetWindowWMInfo failed")
        if info.subsystem != SDL_SYSWM_KMSDRM:
            raise RuntimeError(f"not KMSDRM (subsystem {info.subsystem})")
        self.fd = info.drm_fd
        self.gbm_dev = info.gbm_dev
        res = drm.drmModeGetResources(self.fd)
        if not res:
            raise RuntimeError("drmModeGetResources failed")
        self.conn = self.prop = None
        for i in range(res.contents.count_connectors):
            cid = res.contents.connectors[i]
            con = drm.drmModeGetConnector(self.fd, cid)
            if not con or con.contents.connection != 1:
                continue
            for j in range(con.contents.count_props):
                pr = drm.drmModeGetProperty(self.fd, con.contents.props[j])
                if pr and pr.contents.name == b"DPMS":
                    self.conn, self.prop = cid, pr.contents.prop_id
            if self.conn:
                break
        if not self.conn:
            raise RuntimeError("no connected connector with DPMS")

    def set(self, on):
        r = self.drm.drmModeConnectorSetProperty(self.fd, self.conn, self.prop,
                                                 DPMS_ON if on else DPMS_OFF)
        if r:
            raise OSError(-r, "DPMS set failed")


class _PlaneRes(C.Structure):
    _fields_ = [("count_planes", C.c_uint32), ("planes", C.POINTER(C.c_uint32))]


class _ObjProps(C.Structure):
    _fields_ = [("count_props", C.c_uint32), ("props", C.POINTER(C.c_uint32)),
                ("prop_values", C.POINTER(C.c_uint64))]


class _DrmPlane(C.Structure):
    _fields_ = [("count_formats", C.c_uint32), ("formats", C.POINTER(C.c_uint32)),
                ("plane_id", C.c_uint32), ("crtc_id", C.c_uint32), ("fb_id", C.c_uint32),
                ("crtc_x", C.c_uint32), ("crtc_y", C.c_uint32), ("x", C.c_uint32),
                ("y", C.c_uint32), ("possible_crtcs", C.c_uint32), ("gamma_size", C.c_uint32)]


class _VBlank(C.Structure):
    _fields_ = [("type", C.c_uint32), ("sequence", C.c_uint32),
                ("sec", C.c_long), ("usec", C.c_long)]


DRM_MODE_OBJECT_PLANE = 0xEEEEEEEE
GBM_FORMAT_XRGB8888 = 0x34325258
GBM_BO_USE_SCANOUT, GBM_BO_USE_RENDERING = 1, 4
EGL_NATIVE_PIXMAP_KHR, EGL_NONE = 0x30B0, 0x3038


class PlaneFader:
    """Crossfade done by the display hardware (HVS): the new frame sits on
    an overlay plane above the old one and its plane alpha rises once per
    refresh. No GPU work per step, so every 30 Hz refresh gets a step
    (the GPU blend manages one step per two). The frame is composed straight
    into the overlay's scanout buffer through an EGLImage texture."""

    def __init__(self, fd, gbm_dev, w, h):
        drm = C.CDLL("libdrm.so.2")
        drm.drmModeGetPlaneResources.restype = C.POINTER(_PlaneRes)
        drm.drmModeObjectGetProperties.restype = C.POINTER(_ObjProps)
        drm.drmModeObjectGetProperties.argtypes = [C.c_int, C.c_uint32, C.c_uint32]
        drm.drmModeGetProperty.restype = C.POINTER(_DrmModeProperty)
        drm.drmModeGetProperty.argtypes = [C.c_int, C.c_uint32]
        drm.drmModeGetPlane.restype = C.POINTER(_DrmPlane)
        drm.drmModeGetPlane.argtypes = [C.c_int, C.c_uint32]
        drm.drmModeSetPlane.argtypes = [C.c_int] + [C.c_uint32] * 4 + [C.c_int32] * 2 + [C.c_uint32] * 6
        drm.drmModeObjectSetProperty.argtypes = [C.c_int, C.c_uint32, C.c_uint32, C.c_uint32, C.c_uint64]
        drm.drmModeAddFB.argtypes = [C.c_int, C.c_uint32, C.c_uint32, C.c_uint8, C.c_uint8,
                                     C.c_uint32, C.c_uint32, C.POINTER(C.c_uint32)]
        drm.drmWaitVBlank.argtypes = [C.c_int, C.POINTER(_VBlank)]
        self.drm, self.fd, self.w, self.h = drm, fd, w, h
        drm.drmSetClientCap(fd, 2, 1)                # universal planes
        self.crtc = self.plane = self.alpha_prop = None
        res = drm.drmModeGetPlaneResources(fd)
        if not res:
            raise RuntimeError("no plane resources")
        overlays = []
        for i in range(res.contents.count_planes):
            pid = res.contents.planes[i]
            props = self._props(pid)
            pl = drm.drmModeGetPlane(fd, pid).contents
            kind = props.get("type", (None, None))[1]
            if kind == 1 and pl.crtc_id:
                self.crtc, self.crtc_mask = pl.crtc_id, pl.possible_crtcs
            elif kind == 0 and not pl.fb_id and "alpha" in props:
                overlays.append((pid, props["alpha"][0], pl.possible_crtcs))
        if not self.crtc:
            raise RuntimeError("no active primary plane")
        for pid, aprop, crtcs in overlays:
            if crtcs & self.crtc_mask:
                self.plane, self.alpha_prop = pid, aprop
                break
        if not self.plane:
            raise RuntimeError("no free overlay plane with alpha")
        gbm = C.CDLL("libgbm.so.1")
        gbm.gbm_bo_create.restype = C.c_void_p
        gbm.gbm_bo_create.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32, C.c_uint32, C.c_uint32]
        gbm.gbm_bo_get_handle.restype = C.c_uint64
        gbm.gbm_bo_get_handle.argtypes = [C.c_void_p]
        gbm.gbm_bo_get_stride.restype = C.c_uint32
        gbm.gbm_bo_get_stride.argtypes = [C.c_void_p]
        self.bo = gbm.gbm_bo_create(gbm_dev, w, h, GBM_FORMAT_XRGB8888,
                                    GBM_BO_USE_SCANOUT | GBM_BO_USE_RENDERING)
        if not self.bo:
            raise RuntimeError("gbm_bo_create failed")
        handle = gbm.gbm_bo_get_handle(self.bo) & 0xFFFFFFFF
        stride = gbm.gbm_bo_get_stride(self.bo)
        fb = C.c_uint32()
        if drm.drmModeAddFB(fd, w, h, 24, 32, stride, handle, C.byref(fb)):
            raise RuntimeError("drmModeAddFB failed")
        self.fb = fb.value
        egl = C.CDLL("libEGL.so.1")
        egl.eglGetCurrentDisplay.restype = C.c_void_p
        egl.eglGetProcAddress.restype = C.c_void_p
        egl.eglGetProcAddress.argtypes = [C.c_char_p]
        create = C.CFUNCTYPE(C.c_void_p, C.c_void_p, C.c_void_p, C.c_uint, C.c_void_p,
                             C.POINTER(C.c_int))(egl.eglGetProcAddress(b"eglCreateImageKHR"))
        target = C.CFUNCTYPE(None, C.c_uint, C.c_void_p)(
            egl.eglGetProcAddress(b"glEGLImageTargetTexture2DOES"))
        attrs = (C.c_int * 1)(EGL_NONE)
        self.image = create(egl.eglGetCurrentDisplay(), None, EGL_NATIVE_PIXMAP_KHR,
                            self.bo, attrs)
        if not self.image:
            raise RuntimeError("eglCreateImageKHR failed")
        tex = Texture.__new__(Texture)          # storage = the scanout buffer
        tex.aw, tex.ah, tex.w, tex.h, tex._fbo = w, h, w, h, None
        t = C.c_uint()
        GL.glGenTextures(1, C.byref(t))
        tex.id = t.value
        GL.glBindTexture(TEX2D, tex.id)
        for k, val in ((MIN_F, NEAREST), (MAG_F, NEAREST), (WRAP_S, CLAMP), (WRAP_T, CLAMP)):
            GL.glTexParameteri(TEX2D, k, val)
        target(TEX2D, self.image)
        tex.target()                            # raises if not renderable
        self.tex = tex
        self.shown = False
        self.paced = False      # set once alpha() is seen to wait for the refresh

    def _props(self, obj):
        out = {}
        op = self.drm.drmModeObjectGetProperties(self.fd, obj, DRM_MODE_OBJECT_PLANE)
        if not op:
            return out
        for j in range(op.contents.count_props):
            pr = self.drm.drmModeGetProperty(self.fd, op.contents.props[j])
            if pr:
                out[pr.contents.name.decode()] = (pr.contents.prop_id, op.contents.prop_values[j])
        return out

    def alpha(self, a):
        self.drm.drmModeObjectSetProperty(self.fd, self.plane, DRM_MODE_OBJECT_PLANE,
                                          self.alpha_prop, max(0, min(65535, int(a))))

    def show(self):
        if self.drm.drmModeSetPlane(self.fd, self.plane, self.crtc, self.fb, 0,
                                    0, 0, self.w, self.h, 0, 0, self.w << 16, self.h << 16):
            raise OSError("drmModeSetPlane failed")
        self.shown = True

    def hide(self):
        self.drm.drmModeSetPlane(self.fd, self.plane, self.crtc, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        self.shown = False

    def vblank(self):
        v = _VBlank(1, 1, 0, 0)                 # DRM_VBLANK_RELATIVE, next one
        if self.drm.drmWaitVBlank(self.fd, C.byref(v)):
            time.sleep(1 / 30)


# --------------------------------------------------------------------------- #
# the display
# --------------------------------------------------------------------------- #

def make_display(base_cls, cfg):
    """A GL subclass of the app's Display (passed in: the app may run as
    __main__). Raises if GL / KMS is not usable; the caller falls back."""

    class GLDisplay(base_cls):
        _GL_CACHE = 1           # GPU entries (backdrop + scaled cover): only the cover on screen
        RENDERER = "gl"
        SMOOTH = True           # crossfades run at the display's frame rate

        def _open_framebuffer(self, dev="/dev/fb0"):
            pygame = self.pygame
            _load_gl()
            ga = pygame.display.gl_set_attribute
            ga(pygame.GL_CONTEXT_PROFILE_MASK, pygame.GL_CONTEXT_PROFILE_ES)
            ga(pygame.GL_CONTEXT_MAJOR_VERSION, 2)
            ga(pygame.GL_CONTEXT_MINOR_VERSION, 0)
            ga(pygame.GL_DOUBLEBUFFER, 1)
            ga(pygame.GL_DEPTH_SIZE, 0)
            # Two window buffers, not three or four: 12.6 MB each at 2048x1536.
            os.environ.setdefault("SDL_VIDEO_DOUBLE_BUFFER", "1")
            scr = pygame.display.set_mode(
                (0, 0), pygame.OPENGL | pygame.DOUBLEBUF | pygame.FULLSCREEN)
            self.w, self.h = scr.get_size()
            self.bpp = 32
            SDL.SDL_GL_SetSwapInterval(1)
            GL.glPixelStorei(UNPACK_ALIGN, 1)
            self._gl_ready = False
            self._dark = False
            self._dpms = None
            try:
                self._dpms = Dpms()
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] GL: no DPMS control ({exc}); screen stays lit when resting",
                      flush=True)
            print(f"GL: {GL.glGetString(0x1F01).decode()} | "
                  f"{GL.glGetString(0x1F02).decode()} | {self.w}x{self.h}", flush=True)

        def _unbind_fbcon(self):
            pass

        # -- lazy GPU state (needs cw/ch, set after _open_framebuffer) ------ #
        def _gl(self):
            if self._gl_ready:
                return self.pipe
            t = time.monotonic()
            self.pipe = Pipeline(self.cw, self.ch)
            # Two persistent canvas-sized textures, no big transient ones
            # (freed textures linger in Mesa's BO cache): `canvas` holds the
            # frame on screen, `spare` is the scratch of the GPU passes and
            # the target of a crossfade, after which the two swap.
            # canvas: the frame on screen, in SCREEN orientation (w x h).
            # spare: scratch for the canvas-oriented passes and the crossfade
            # target, so it holds either orientation.
            self.canvas = Texture(self.w, self.h)
            self.spare = Texture(max(self.w, self.cw), max(self.h, self.ch))
            self._gpu = {}                     # id(cover) -> (cover, bg_tex, cover_tex)
            self._on_screen = None
            self._pre = None                   # (cover, bg_tex): next track's backdrop, computed ahead
            lut = self._veil_lut()
            self.veil = _bytes_tex(256, 1, bytes(v for x in lut for v in (x, x, x, 255)))
            self._ov_tex = None
            self._ov_tex_key = None
            self._rows = {}
            self._pz = self._pause_layer()
            self._fader = None
            if self._dpms is not None and os.environ.get("LCD_GL_NO_PLANE_FADE") is None:
                try:
                    self._fader = PlaneFader(self._dpms.fd, self._dpms.gbm_dev, self.w, self.h)
                except Exception as exc:  # noqa: BLE001
                    print(f"[warn] GL: no hardware crossfade ({exc}); blending on the GPU",
                          flush=True)
            self._gl_ready = True
            print(f"GL: pipeline ready in {(time.monotonic() - t) * 1000:.0f}ms, "
                  f"{mem_available_mb()} MB available", flush=True)
            return self.pipe

        def _veil_lut(self):
            """The veil blit (per-surface alpha) as a table: depends only on
            the backdrop byte (tint and alpha are constants)."""
            pygame = self.pygame
            v = pygame.Surface((256, 1), 0, 24)
            for i in range(256):
                v.set_at((i, 0), (i, i, i))
            veil = pygame.Surface((256, 256), 0, 32, (0xFF0000, 0xFF00, 0xFF, 0))  # = the default canvas format
            veil.fill(self._BG_TINT)
            veil.set_alpha(self._BG_TINT_ALPHA)
            v.blit(veil, (0, 0))
            return [v.get_at((i, 0))[0] for i in range(256)]

        def _row_alpha_tex(self, key, surf):
            t = self._rows.get(key)
            if t is None:
                h = surf.get_height()
                b = bytearray()
                for y in range(h):
                    a = surf.get_at((0, y))[3]
                    b += bytes((a, a, a, 255))
                t = self._rows[key] = _bytes_tex(h, 1, b)
            return t

        def _pause_layer(self):
            pygame = self.pygame
            cw, ch = self.cw, self.ch
            bw = max(14, cw // 22)
            bh = max(48, cw // 6)
            gap, r = bw, max(3, bw // 3)
            disc_r = int(bh * 0.95)
            cx, cy = cw // 2, (ch - self._info_h) // 2
            disc = pygame.Surface((disc_r * 2, disc_r * 2), pygame.SRCALPHA)
            pygame.draw.circle(disc, (0, 0, 0, 115), (disc_r, disc_r), disc_r)
            bars = pygame.Surface((disc_r * 2, disc_r * 2), pygame.SRCALPHA)
            ox, oy = cx - disc_r, cy - disc_r
            for x0 in (cx - gap // 2 - bw, cx + gap // 2):
                pygame.draw.rect(bars, (255, 255, 255, 255),
                                 (x0 - ox, cy - bh // 2 - oy, bw, bh), border_radius=r)
            n = disc_r * 2
            b = bytearray(n * n * 4)
            for y in range(n):
                for x in range(n):
                    i = 4 * (y * n + x)
                    b[i] = disc.get_at((x, y))[3]
                    b[i + 1] = 255 if bars.get_at((x, y))[3] else 0
                    b[i + 3] = 255
            return _bytes_tex(n, n, b), (ox, oy, n, n)

        # -- per-cover GPU entries ----------------------------------------- #
        def _entry(self, cover):
            e = self._gpu.get(id(cover))
            if e is not None and e[0] is cover:
                return e
            pipe = self._gl()
            self._make_room()
            avail = mem_available_mb()
            if avail is not None and avail < MEM_FLOOR_MB:
                print(f"[error] GL: only {avail} MB available before a cover upload; "
                      f"restarting to free memory", flush=True)
                os._exit(75)
            t0 = _t()
            src = bg = cov = None
            try:
                src = self._upload_cover(cover)
                t1 = _t()
                x, y, w, h = self._cover_geom(cover)
                cov = Texture(max(1, w), max(1, h))
                pre = self._pre
                if pre is not None and pre[0] is cover:
                    bg, self._pre = pre[1], None    # computed ahead during playback
                    self._scale_into(src, cov, w, h)
                    t2 = t3 = _t()
                elif self.cfg.background == "black":
                    self._scale_into(src, cov, w, h)
                    t2 = t3 = _t()
                else:
                    bg = Texture(self.cw, self.ch)
                    pipe.scratch = [src, bg]        # bg is free until the backdrop lands in it
                    pipe.smoothscale(src, w, h, out=cov)
                    t2 = _t()
                    self._gpu_background(src, bg)
                    t3 = _t()
            except BaseException:
                for t in (bg, cov):
                    if t is not None:
                        t.delete()
                raise
            finally:
                if src is not None:
                    self._release(src)
            _log(f"entry {cover.get_width()}x{cover.get_height()}: upload {(t1 - t0) * 1000:.0f} "
                 f"scale {(t2 - t1) * 1000:.0f} backdrop {(t3 - t2) * 1000:.0f} ms | "
                 f"textures {Texture.live / 1048576:.0f} MB, {len(self._gpu) + 1} entries")
            return self._remember(cover, bg, cov)

        def _upload_cover(self, cover):
            """The cover into `spare` (every intermediate of the scaling and
            backdrop passes fits in it); a cover too big gets its own."""
            fit = _fit_within(*cover.get_size(), min(self.cw, self.ch))
            if fit is not None:
                cover = self.pygame.transform.smoothscale(cover, fit)
            w, h = cover.get_size()
            if w <= self.spare.aw and h <= self.spare.ah:
                return self.spare.upload_surface(cover)
            t = Texture(max(w, self.cw), max(h, self.ch))
            return t.upload_surface(cover)

        def _release(self, src):
            if src is not self.spare:
                src.delete()

        def _scale_into(self, src, out, w, h):
            """smoothscale(src) -> out with only src and out as buffers (src
            is clobbered when both axes change)."""
            pipe = self.pipe
            if (w, h) == (src.w, src.h) or w == src.w or h == src.h:
                pipe.scratch = [src, out]
                pipe.smoothscale(src, w, h, out=out)
                return
            pipe.scratch = [src, out]
            mid = pipe.smoothscale(src, w, src.h)          # X: src -> out
            pipe.smoothscale(mid, w, h, out=None)           # Y: out -> src
            pipe.copy(src, out)

        def _make_room(self):
            """Evict before building (a third entry would be 22 MB more at the
            peak); never the cover on screen (text fades re-render it)."""
            while len(self._gpu) >= self._GL_CACHE:
                # The frame on screen lives in `canvas`, so even its entry can
                # go when a new cover is built (a crossfade blends canvases).
                victim = next((k for k, e in self._gpu.items()
                               if e[0] is not self._on_screen), next(iter(self._gpu)))
                _, b, c = self._gpu.pop(victim)
                for t in (b, c):
                    if t is not None:
                        t.delete()

        def _remember(self, cover, bg, cov):
            e = (cover, bg, cov)
            self._gpu[id(cover)] = e
            return e

        def _gpu_background(self, ctex, out):
            """_background(cover), exactly, on the GPU into `out`; the passes
            ping-pong between ctex (clobbered) and out."""
            pipe = self.pipe
            pipe.scratch = [ctex, out]
            cw, ch = self.cw, self.ch
            iw, ih = ctex.w, ctex.h
            s = max(cw / iw, ch / ih)
            sw, sh = max(1, round(iw * s)), max(1, round(ih * s))
            sat = pipe.smoothscale(ctex, sw, sh, crop=((sw - cw) // 2, 0, cw, ch),
                                   sat=self._BG_SAT)
            tw = max(6, round(self._LMS_VIEWPORT_W / self._LMS_FILTER_PX))
            th = max(6, round(tw * ch / cw))
            cur = pipe.smoothscale(sat, tw, th)
            zw, zh = round(cw * self._BG_ZOOM), round(ch * self._BG_ZOOM)
            bw, bh = tw * 2, th * 2
            while bw < zw or bh < zh:
                cur = pipe.smoothscale(cur, min(bw, zw), min(bh, zh))
                bw *= 2
                bh *= 2
            big = pipe.smoothscale(cur, zw, zh, crop=((zw - cw) // 2, (zh - ch) // 2, cw, ch))
            if big is out:                       # veil can't read and write one texture
                pipe.lut3(big, self.veil, ctex)
                pipe.copy(ctex, out)
            else:
                pipe.lut3(big, self.veil, out)

        def prewarm_background(self, cover):
            """The next track's backdrop (the 0.4 s part of an entry) on the
            GPU ahead of time, in one slot (12.6 MB), when memory allows; the
            swap then only scales the cover. The full entry (22 MB) would be
            too much next to the one on screen on this 512 MB Pi."""
            if cover is None or self.cfg.background == "black":
                return
            self._gl()
            if self._pre is not None and self._pre[0] is cover:
                return
            e = self._gpu.get(id(cover))
            if e is not None and e[0] is cover:
                return
            self._drop_pre()
            avail = mem_available_mb()
            if avail is not None and avail < PREWARM_FLOOR_MB:
                _log(f"prewarm skipped: {avail} MB available")
                return
            t0 = _t()
            src = self._upload_cover(cover)
            bg = None
            try:
                bg = Texture(self.cw, self.ch)
                self._gpu_background(src, bg)
            except BaseException:
                if bg is not None:
                    bg.delete()
                raise
            finally:
                self._release(src)
            self._pre = (cover, bg)
            _log(f"prewarm backdrop {cover.get_width()}x{cover.get_height()}: "
                 f"{(_t() - t0) * 1000:.0f} ms")

        def _drop_pre(self):
            if getattr(self, "_pre", None) is not None:
                self._pre[1].delete()
                self._pre = None

        def adopt_background(self, old, new):
            e = self._gpu.get(id(old))
            if e is None or e[0] is not old or e[1] is None:
                return False
            del self._gpu[id(old)]
            e[2].delete()
            x, y, w, h = self._cover_geom(new)
            src = self._upload_cover(new)
            cov = None
            try:
                cov = Texture(max(1, w), max(1, h))
                self._scale_into(src, cov, w, h)
            except BaseException:
                if cov is not None:
                    cov.delete()
                e[1].delete()
                raise
            finally:
                self._release(src)
            self._remember(new, e[1], cov)
            return True

        def drop_background(self, cover):
            if self._gl_ready and self._pre is not None and self._pre[0] is cover:
                self._drop_pre()
            e = self._gpu.get(id(cover)) if self._gl_ready else None
            if e is not None and e[0] is cover:
                del self._gpu[id(cover)]
                for t in e[1:]:
                    if t is not None:
                        t.delete()

        # -- frames --------------------------------------------------------- #
        def _compose_gl(self, cover, np, text_alpha, out):
            """GPU _compose into canvas `out`; False = not on the GPU path."""
            if cover is None:
                return False
            pipe = self._gl()
            self._status_key = None
            self._on_screen = cover
            band_top = self._band_top(cover)
            self._cur_band_top = band_top
            _, bg, cov = self._entry(cover)
            x, y, w, h = self._cover_geom(cover)
            u = dict(cover=cov, cover_asize=(cov.aw, cov.ah), cover_rect=(x, y, w, h),
                     has_cover=1.0)
            if bg is None:                                  # background = black
                bg = self._black_bg()
            u["bg"] = bg
            if self._info_h > 0:
                ss, sy = self._cover_shadow(band_top)
                u.update(shadow=self._row_alpha_tex(("s", band_top), ss),
                         shadow_y0=sy, shadow_h=ss.get_height())
            else:
                u.update(shadow=pipe.dummy, shadow_y0=0, shadow_h=0)
            if self._info_h > 0 and self.cfg.info_wash > 0:
                ws, wy = self._wash_overlay(band_top)
                u.update(wash=self._row_alpha_tex(("w", band_top, self.cfg.info_wash), ws),
                         wash_y0=wy, wash_h=ws.get_height())
            else:
                u.update(wash=pipe.dummy, wash_y0=0, wash_h=0)
            ov = self._text_overlay(np) if text_alpha > 0 else None
            if ov is not None:
                if self._ov_tex_key != self._ov_key:
                    if self._ov_tex is None or self._ov_tex.aw < ov.get_width() \
                            or self._ov_tex.ah < ov.get_height():
                        if self._ov_tex is not None:
                            self._ov_tex.delete()
                        self._ov_tex = Texture(self.cw, max(ov.get_height(), self.ch // 4))
                    self._ov_tex.upload_surface(ov, alpha=True)
                    self._ov_tex_key = self._ov_key
                t = self._ov_tex
                u.update(ov=t, ov_asize=(t.aw, t.ah), ov_y0=self._ov_y,
                         ov_size=(t.w, t.h), text_alpha=text_alpha)
            else:
                u.update(ov=pipe.dummy, ov_asize=(1, 1), ov_y0=0, ov_size=(0, 0), text_alpha=0)
            pz, rect = self._pz
            u.update(pz=pz, pz_asize=(pz.aw, pz.ah), pz_rect=rect,
                     pause_on=1.0 if np.mode == "pause" else 0.0, bar_col=(228, 228, 234))
            pipe.compose(out, (self.w, self.h), self.rot, **u)
            self._frame_meta = (id(cover), np.mode, band_top,
                                self._ov_y if ov is not None else None)
            return True

        def _black_bg(self):
            t = getattr(self, "_blackbg", None)
            if t is None:
                t = self._blackbg = Texture(self.cw, self.ch)
                t.target()
                GL.glClearColor(8 / 255, 8 / 255, 10 / 255, 1.0)
                GL.glClear(COLOR_BIT)
            return t

        def _show(self):
            if self._dark:
                return            # CRTC off (DPMS): no page flips; shown on wake
            self.pipe.present(self.canvas, (self.w, self.h))
            self.pygame.display.flip()
            _log("show")

        def _frame_into(self, cover, np, text_alpha, out):
            if self._compose_gl(cover, np, text_alpha, out):
                self._statusbg = None          # 12.6 MB back; reloaded for a status screen
            else:
                super()._compose(cover, np, text_alpha)
                self._screen_to(out)
                self._frame_meta = None

        def render(self, cover, np, text_alpha: int = 255):
            self.wake()
            self._gl()
            t0 = _t()
            self._frame_into(cover, np, text_alpha, self.canvas)
            t1 = _t()
            self._show()
            _log(f"render: compose {(t1 - t0) * 1000:.0f} show {(_t() - t1) * 1000:.0f} ms")

        def _fade_rect(self, before, after):
            """Screen rectangle that can differ between two frames: the text
            band when the cover, pause state and layout are unchanged (same
            album), else the whole screen."""
            if (before is None or after is None or before[:3] != after[:3]):
                return None
            ys = [y for y in (before[3], after[3]) if y is not None]
            y0 = min(ys) if ys else None
            if y0 is None:
                return None
            x0, x1, y1 = 0, self.cw, self.ch          # canvas rows y0..ch, full width
            cw, ch = self.cw, self.ch
            if self.rot == 0:
                return (x0, y0, x1 - x0, y1 - y0)
            if self.rot == 180:
                return (cw - x1, ch - y1, x1 - x0, y1 - y0)
            if self.rot == 90:                          # S = (ch-1-y, x)
                return (ch - y1, x0, y1 - y0, x1 - x0)
            return (y0, cw - x1, y1 - y0, x1 - x0)     # 270: S = (y, cw-1-x)

        def crossfade(self, cover, np, text_alpha: int = 255, seconds: float = 0.4,
                      abort_check=None):
            if seconds <= 0 or self.blanked or self._dark:
                self.render(cover, np, text_alpha)
                return
            self.wake()
            self._gl()
            if self._fader is not None:
                try:
                    self._plane_fade(cover, np, text_alpha, seconds, abort_check)
                    return
                except Exception as exc:  # noqa: BLE001
                    print(f"[warn] GL: hardware crossfade failed ({exc}); "
                          f"blending on the GPU from now on", flush=True)
                    try:
                        self._fader.hide()
                    except Exception:  # noqa: BLE001
                        pass
                    self._fader = None
            before = getattr(self, "_frame_meta", None)
            self._frame_meta = None
            self._frame_into(cover, np, text_alpha, self.spare)   # builds entries first
            new = self.spare
            frect = self._fade_rect(before, getattr(self, "_frame_meta", None))
            GL.glFinish()            # the new frame is ready: every fade step shows
            # Vsync stays on: a full-frame blend takes ~45-50 ms, so each step
            # holds exactly two 30 Hz refreshes (even steps; without vsync
            # they alternate 1 and 2 refreshes, which judders). The clock
            # starts one step early so the first frame already blends.
            t0 = time.monotonic() - 1 / 15
            frames = 0
            for i in range(120):                    # belt: ~4 s at 30 fps
                k = min(1.0, (time.monotonic() - t0) / seconds)
                if i == 119 or (abort_check is not None and abort_check()):
                    k = 1.0
                if k >= 1.0:
                    break
                tf = time.monotonic()
                self.pipe.present(self.canvas, (self.w, self.h), b=new, k=k, frect=frect)
                tp = _t()
                self.pygame.display.flip()
                frames += 1
                _log(f"  fade frame k={k:.2f}: draw {(tp - tf) * 1000:.0f} flip {(time.monotonic() - tp) * 1000:.0f} ms")
            self.pipe.copy(new, self.canvas)    # the new frame becomes the canvas
            self._show()
            _log(f"crossfade: {frames} frames in {(time.monotonic() - t0) * 1000:.0f} ms"
                 f" ({'text band' if frect else 'full'})")

        def _plane_fade(self, cover, np, text_alpha, seconds, abort_check):
            self._plane_fade_paint(
                lambda out: self._frame_into(cover, np, text_alpha, out), seconds, abort_check)

        def _plane_fade_paint(self, paint, seconds, abort_check=None):
            """New frame (paint(out)) on the overlay plane, plane alpha eased
            0 -> 1 once per refresh, then the new frame moves to the primary
            plane and the overlay goes away (same pixels: no visible step)."""
            f = self._fader
            paint(f.tex)                                        # builds the entry first
            GL.glFinish()
            f.alpha(0)
            f.show()
            # The canvas gets the same frame on the GPU while the HVS fades.
            paint(self.canvas)
            GL.glFlush()
            t0 = time.monotonic()
            steps = 0
            # fkms applies a plane property at the next refresh and the call
            # returns then (~33 ms): that call is the pacing. Only when it
            # returns at once is an explicit vblank wait needed.
            while True:
                if not f.paced:
                    f.vblank()
                k = (time.monotonic() - t0) / seconds
                if k >= 1.0 or (abort_check is not None and abort_check()):
                    break
                ta = time.monotonic()
                f.alpha(65535 * k * k * (3.0 - 2.0 * k))        # ease in-out
                f.paced = (time.monotonic() - ta) > 0.020
                steps += 1
            f.alpha(65535)
            self._show()                 # new frame on the primary (vsynced flip)
            f.vblank()
            f.hide()
            _log(f"plane crossfade: {steps} steps in {(time.monotonic() - t0) * 1000:.0f} ms")

        def status_screen(self, msg):
            if self._statusbg is None and (self._status_key != msg or self.blanked):
                self._statusbg = self._load_statusbg()
            return super().status_screen(msg)

        def _screen_to(self, out):
            """The CPU canvas (status screens, fallback) -> `out`, rotated to
            the screen, through `spare` (canvas-oriented upload)."""
            tmp = self.spare if out is not self.spare else Texture(self.cw, self.ch)
            tmp.upload_surface(self.screen)
            self.pipe.rotate(tmp, out, (self.w, self.h), self.rot)
            if tmp is not self.spare:
                tmp.delete()

        def present(self):
            """CPU-composed self.screen (status screens) -> panel; from a
            cover it fades over like a track change."""
            self._gl()
            from_cover = getattr(self, "_frame_meta", None) is not None
            self._frame_meta = None
            seconds = getattr(self.cfg, "track_fade_seconds", 0)
            if (self._fader is not None and from_cover and seconds > 0
                    and not self.blanked and not self._dark):
                try:
                    self._plane_fade_paint(self._screen_to, seconds)
                    return
                except Exception as exc:  # noqa: BLE001
                    print(f"[warn] GL: hardware crossfade failed ({exc})", flush=True)
                    try:
                        self._fader.hide()
                    except Exception:  # noqa: BLE001
                        pass
                    self._fader = None
            self._screen_to(self.canvas)
            self._show()

        def blank(self):
            if self.blanked:
                return
            self.blanked = True
            self._gl()
            self._frame_meta = None
            self.canvas.size(self.w, self.h).target()
            GL.glClearColor(0.0, 0.0, 0.0, 1.0)
            GL.glClear(COLOR_BIT)
            self._show()

        # -- HDMI power (HdmiPower uses this instead of its shell commands) - #
        def hdmi_power_query(self):
            return True

        def hdmi_power_set(self, on):
            """DPMS on the connector; False = not available (caller falls back)."""
            if self._dpms is None:
                return False
            if not on:
                self._dark = True
                self._dpms.set(False)
            else:
                self._dpms.set(True)
                self._dark = False
                if self._gl_ready:
                    self._show()           # the newest frame (painted while dark)
            return True

        def quit(self):
            try:
                self.pygame.display.quit()
            finally:
                self.pygame.quit()

    return GLDisplay(cfg)

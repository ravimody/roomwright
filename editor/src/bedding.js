// The `bedding` part's maths for the editor: the same as tools/softgoods.py (keep the two in step; tests/test_bedding.py
// compares them). Plain numbers, no three.js, so node can run it. Frame: the part's own (origin at the mattress's base
// centre, x right, y toward the head, z up); kit.js maps it to the editor frame.

export const STYLES = {
  duvet: { t: 0.05, r: 0.07, ripple: 0.016, puff: 0.007, flare: 0.03, drop: 0.25, foldBack: 0.35, pillowH: 0.15, skew: 0 },
  coverlet: { t: 0.012, r: 0.025, ripple: 0.005, puff: 0.0015, flare: 0.006, drop: 0.3, foldBack: 0.3, pillowH: 0.13, skew: 0 },
  rumpled: { t: 0.04, r: 0.08, ripple: 0.026, puff: 0.016, flare: 0.05, drop: 0.27, foldBack: 0.5, pillowH: 0.15, skew: 0.12 },
};
const ALIASES = { tailored: "coverlet", quilt: "coverlet", casual: "rumpled" };
const ROLES = {
  duvet: ["material", "#ecebe6"], sheet: ["sheet", "#f5f3ee"], pillow: ["pillow", null], accent: ["accent", null],
  throw: ["throw", "#9a8e7e"], skirt: ["skirt", null],
};
const STEP = 0.025;
const TAU = 2 * Math.PI;

export function styleOf(p) {
  const name = ALIASES[p.style ?? "duvet"] ?? p.style ?? "duvet";
  return name in STYLES ? name : "duvet";
}

export function materialRefs(p) {
  const refs = Object.fromEntries(Object.entries(ROLES).map(([role, [key]]) => [role, typeof p[key] === "string" ? p[key] : null])); // throw, skirt: true or a material
  refs.pillow = refs.pillow ?? refs.sheet;
  refs.accent = refs.accent ?? refs.pillow;
  refs.skirt = refs.skirt ?? refs.sheet;
  return refs;
}

export const defaultHex = (role) => ROLES[role][1] ?? ROLES.sheet[1];

const wave = (q) => 0.7 * Math.sin((TAU * q) / 0.37 + 0.7) + 0.3 * Math.sin((TAU * q) / 0.21 + 2.1);
const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);
const rad = (d) => (d * Math.PI) / 180;

function pillows(w, d, h, n, st) {
  const head = d / 2, nb = n === 1 ? 1 : 2;
  const pw = Math.max(0.3, nb === 1 ? Math.min(0.76, w - 0.12) : Math.min(0.92, (w - 0.06) / 2 - 0.02));
  const pd = Math.max(0.3, Math.min(0.5, pw * 0.72)), ph = st.pillowH, out = [];
  const tb = rad(35);
  const yb = head - 0.02 - (pd / 2 * Math.cos(tb) + ph / 2 * Math.sin(tb));
  const zb = h + 0.8 * (pd / 2 * Math.sin(tb) + ph / 2 * Math.cos(tb));
  const xs = nb === 1 ? [0] : [-(pw / 2 + 0.01), pw / 2 + 0.01];
  xs.forEach((x, i) => out.push({ name: `pillow ${i + 1}`, size: [pw, pd, ph], at: [x, yb, zb], rot: [35, 0, 0], puff: 0.9, role: "pillow" }));
  let front = yb - (pd / 2 * Math.cos(tb) + ph / 2 * Math.sin(tb));
  const nf = Math.max(0, n - 2);
  if (nf) {
    const fw = Math.min(0.5, pw * 0.75), fd = fw * 0.9, fh = ph * 0.9, tf = rad(25);
    const yf = yb - 0.1 - 0.3 * (fd / 2 * Math.cos(tf));
    const zf = h + 0.8 * (fd / 2 * Math.sin(tf) + fh / 2 * Math.cos(tf)) + 0.02;
    const fx = nf === 1 ? [0] : [-(fw / 2 + 0.02), fw / 2 + 0.02];
    fx.forEach((x, i) => out.push({ name: `accent pillow ${i + 1}`, size: [fw, fd, fh], at: [x, yf, zf], rot: [25, 0, 0], puff: 1, role: "accent" }));
    front = Math.min(front, yf - (fd / 2 * Math.cos(tf) + fh / 2 * Math.sin(tf)));
  }
  return [out, front];
}

class Drape {
  constructor(w, d, h, st, drop, floor, ripple) {
    const t = st.t, r = st.r, clear = 0.3 * (r - t / 2) + 0.004;
    Object.assign(this, { t, r, ripple, puff: st.puff, flare: st.flare, floor });
    this.zt = h + clear + t / 2;
    this.a = w / 2 + clear + t / 2 - r;
    this.yf = -d / 2 - clear - t / 2 + r;
    this.zh = Math.max(h - drop, floor + 0.012 + t / 2);
    const fall = this.zt - this.zh;
    if (fall < r) [this.phi, this.vert] = [Math.acos(clamp((r - fall) / r, -1, 1)), 0];
    else [this.phi, this.vert] = [Math.PI / 2, fall - r];
    this.L = r * this.phi + this.vert;
  }

  profile(e) {
    const r = this.r;
    if (e <= r * this.phi) {
      const th = e / r;
      return [r * Math.sin(th), this.zt - r * (1 - Math.cos(th)), Math.sin(th), Math.cos(th), Math.sin(th), 0];
    }
    const v = e - r * this.phi, u = this.vert > 1e-6 ? v / this.vert : 1;
    return [r + this.flare * u * u, this.zt - r - v, 1, 0, 1, u];
  }

  point(s, y, lift = 0, emax = null, droop = 0.35) {
    const a = this.a, yf = this.yf, cap = emax == null ? this.L : Math.min(emax, this.L);
    const ex = Math.min(Math.max(Math.abs(s) - a, 0), cap), ey = Math.min(Math.max(yf - y, 0), cap);
    let e = Math.hypot(ex, ey);
    if (e > cap) e = emax == null && this.vert > 0 ? cap + droop * (e - cap) : cap;
    const bx = clamp(s, -a, a), by = Math.max(y, yf);
    if (e < 1e-9) {
      const z = this.zt + lift + this.puff * (0.5 * Math.sin((TAU * s) / 0.47 + 1.3) * Math.sin((TAU * y) / 0.61 + 0.4) + 0.5 * Math.sin((TAU * (s + 0.7 * y)) / 0.83));
      return [bx, by, z];
    }
    const nx = ex ? (Math.sign(s) || 1) * (ex / e) : 0, ny = -ey / e;
    let [o, z, no, nz, hang, u] = this.profile(e);
    if (e > this.L) z -= e - this.L;
    o += this.ripple * hang * (0.35 + 0.65 * u) * (nx * nx * wave(y) + ny * ny * wave(s)) + lift * no;
    z = Math.max(z + lift * nz, this.floor + this.t / 2 + 0.003);
    return [bx + nx * o, by + ny * o, z];
  }

  grid(y0, y1, lift = 0, emax = null, skew = 0) {
    const span = this.a + (emax == null ? this.L : Math.min(emax, this.L));
    const cols = Math.max(2, Math.floor((2 * span) / STEP) + 1), n = Math.max(2, Math.floor((y0 - y1) / STEP) + 1), rows = [];
    for (let c = 0; c < cols; c++) {
      const s = -span + (2 * span * c) / (cols - 1);
      const top = y0 - skew * (0.5 + 0.5 * clamp(s / Math.max(this.a, 1e-6), -1, 1));
      const row = [];
      for (let k = 0; k < n; k++) row.push(this.point(s, top + ((y1 - top) * k) / (n - 1), lift, emax));
      rows.push(row);
    }
    return rows;
  }
}

function skirt(w, d, floor) {
  const off = 0.008, rc = 0.03, x0 = w / 2 + off, y0 = -d / 2 - off, yh = d / 2 - 0.02;
  const path = [[-x0, yh], [-x0, y0 + rc]];
  for (let k = 1; k < 4; k++) { const a = (Math.PI / 8) * k; path.push([-x0 + rc - rc * Math.cos(a), y0 + rc - rc * Math.sin(a)]); }
  path.push([-x0 + rc, y0], [x0 - rc, y0]);
  for (let k = 1; k < 4; k++) { const a = (Math.PI / 8) * k; path.push([x0 - rc + rc * Math.sin(a), y0 + rc - rc * Math.cos(a)]); }
  path.push([x0, y0 + rc], [x0, yh]);
  const seg = path.slice(1).map((q, i) => Math.hypot(q[0] - path[i][0], q[1] - path[i][1]));
  const total = seg.reduce((x, y) => x + y, 0), n = Math.max(2, Math.floor(total / 0.02) + 1), rows = [];
  for (let k = 0; k < n; k++) {
    let q = (total * k) / (n - 1), i = 0;
    while (i < seg.length - 1 && q > seg[i]) q -= seg[i++];
    const [xa, ya] = path[i], [xb, yb] = path[i + 1], L = seg[i] || 1, u = seg[i] ? q / seg[i] : 0;
    const tx = (xb - xa) / L, ty = (yb - ya) / L, pleat = 0.007 * Math.sin((TAU * ((total * k) / (n - 1))) / 0.12);
    const x = xa + (xb - xa) * u, y = ya + (yb - ya) * u;
    rows.push([0, 1, 2, 3].map((j) => {
      const f = j / 3, o = pleat * f - 0.016 * (1 - f);
      return [x + ty * o, y - tx * o, 0.01 + (floor + 0.008 - 0.01) * f];
    }));
  }
  return rows;
}

export function bedding(p) {
  const [w, d, h] = p.size, st = STYLES[styleOf(p)];
  const floor = (p.floor ?? 0) - (p.at ?? [0, 0, 0])[2];
  const drop = Math.max(0, p.drop ?? st.drop), fold = Math.max(0, p.foldBack ?? st.foldBack);
  const n = Math.trunc(clamp(p.pillows ?? 2, 0, 4)), ripple = p.ripple ?? st.ripple;
  const cushions = [{ name: "mattress", size: [w, d, h], at: [0, 0, h / 2], puff: 0.15, role: "sheet" }];
  const [pil, front] = n ? pillows(w, d, h, n, st) : [[], d / 2 - 0.05];
  cushions.push(...pil);
  const cloth = new Drape(w, d, h, st, drop, floor, ripple);
  let yHead = front - (n ? 0.03 : 0);
  if (fold > 0) yHead = Math.min(yHead + 0.04, d / 2 - 0.03);
  const yFoot = cloth.yf - cloth.L;
  const cloths = [{ name: "duvet", role: "duvet", t: st.t, rows: cloth.grid(yHead, yFoot, 0, null, st.skew) }];
  if (fold > 0) {
    const band = Math.min(fold, yHead - cloth.yf - 0.1);
    if (band > 0.02) cloths.push({ name: "turned-down sheet", role: "sheet", t: 0.008, rows: cloth.grid(yHead + 0.005, yHead - band, st.t / 2 + 0.006, null, st.skew) });
  }
  if (p.throw) {
    const y0 = cloth.yf + 0.12 + 0.45;
    cloths.push({ name: "throw", role: "throw", t: 0.018, rows: cloth.grid(y0, cloth.yf + 0.12, st.t / 2 + 0.012, Math.min(0.22, Math.max(cloth.L * 0.8, 0.03))) });
  }
  if (p.skirt && floor < -0.05) cloths.push({ name: "bedskirt", role: "skirt", t: 0.004, rows: skirt(w, d, floor) });
  return { cushions, cloths };
}

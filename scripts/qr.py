"""A small QR code generator (ISO/IEC 18004): bytes in, SVG out. Here so that invoices need no extra package."""

# Error correction level M (a code still reads with about 15% damage), versions 1 to 20, up to 666 bytes of text.
# shortcut: one level and 20 of the 40 sizes; extend the two tables if longer text is ever needed.
ECC_PER_BLOCK = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26)
BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16)

MASKS = (lambda x, y: (x + y) % 2, lambda x, y: y % 2, lambda x, y: x % 3, lambda x, y: (x + y) % 3,
         lambda x, y: (x // 3 + y // 2) % 2, lambda x, y: x * y % 2 + x * y % 3,
         lambda x, y: (x * y % 2 + x * y % 3) % 2, lambda x, y: ((x + y) % 2 + x * y % 3) % 2)


def gf_mul(a, b):
    """Multiply in the field the error correction works in, GF(256) modulo 0x11D."""
    out = 0
    for i in range(7, -1, -1):
        out = (out << 1) ^ (out >> 7) * 0x11D
        out ^= (b >> i & 1) * a
    return out


def ecc(data, degree):
    """Reed-Solomon error correction bytes."""
    gen, root = [0] * (degree - 1) + [1], 1
    for _ in range(degree):
        for j in range(degree):
            gen[j] = gf_mul(gen[j], root) ^ (gen[j + 1] if j + 1 < degree else 0)
        root = gf_mul(root, 2)
    rem = [0] * degree
    for b in data:
        factor = b ^ rem.pop(0)
        rem.append(0)
        rem = [r ^ gf_mul(g, factor) for r, g in zip(rem, gen)]
    return rem


def raw_bits(version):
    """Modules left for data and error correction once the fixed patterns are placed."""
    bits = (16 * version + 128) * version + 64
    if version >= 2:
        align = version // 7 + 2
        bits -= (25 * align - 10) * align - 55
        if version >= 7:
            bits -= 36
    return bits


def codewords(data):
    """Pick the smallest version and return it with its bytes, error correction included and blocks interleaved."""
    for version in range(1, len(BLOCKS) + 1):
        blocks, per = BLOCKS[version - 1], ECC_PER_BLOCK[version - 1]
        total = raw_bits(version) // 8
        size = total - blocks * per
        count_bits = 8 if version < 10 else 16
        if 4 + count_bits + 8 * len(data) <= 8 * size:
            break
    else:
        raise ValueError("too long for a QR code")
    bits = f"{4:04b}{len(data):0{count_bits}b}" + "".join(f"{b:08b}" for b in data)
    bits += "0" * min(4, 8 * size - len(bits))
    bits += "0" * (-len(bits) % 8)
    out = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    out += [(0xEC, 0x11)[i % 2] for i in range(size - len(out))]
    short = size // blocks  # the last blocks are one byte longer when it does not divide evenly
    parts, at = [], 0
    for b in range(blocks):
        n = short + (b >= blocks - size % blocks)
        parts.append(out[at:at + n])
        at += n
    eccs = [ecc(p, per) for p in parts]
    return version, ([p[i] for i in range(short + 1) for p in parts if i < len(p)]
                     + [e[i] for i in range(per) for e in eccs])


def penalty(m):
    """How hard a pattern is to read; the mask with the lowest score is used."""
    n, score = len(m), 0
    for rows in (m, list(zip(*m))):
        for row in rows:
            line = "".join("01"[v] for v in row)
            for run in line.replace("01", "0 1").replace("10", "1 0").split():
                score += len(run) - 2 if len(run) >= 5 else 0
            score += 40 * sum(line.startswith(p, i) for p in ("10111010000", "00001011101") for i in range(n - 10))
    score += 3 * sum(m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1] for y in range(n - 1) for x in range(n - 1))
    return score + 10 * int(abs(sum(map(sum, m)) * 20 - n * n * 10) / (n * n))


def matrix(text):
    """Rows of 1 (dark) and 0 (light), without the white border."""
    version, data = codewords(text.encode("utf-8"))
    n = 17 + 4 * version
    m, fixed = [[0] * n for _ in range(n)], [[False] * n for _ in range(n)]

    def put(x, y, dark):
        if 0 <= x < n and 0 <= y < n:
            m[y][x], fixed[y][x] = int(dark), True

    for i in range(n):  # timing lines
        put(6, i, i % 2 == 0); put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):  # the three corner squares with their white edge
        for dx in range(-4, 5):
            for dy in range(-4, 5):
                put(cx + dx, cy + dy, max(abs(dx), abs(dy)) not in (2, 4))
    if version >= 2:  # small alignment squares
        count = version // 7 + 2
        step = (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
        pos = [6] + [n - 7 - i * step for i in range(count - 1)][::-1]
        for cx in pos:
            for cy in pos:
                if (cx, cy) not in ((6, 6), (6, n - 7), (n - 7, 6)):
                    for dx in range(-2, 3):
                        for dy in range(-2, 3):
                            put(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    if version >= 7:  # version number, twice
        rem = version
        for _ in range(12):
            rem = rem << 1 ^ (rem >> 11) * 0x1F25
        for i in range(18):
            dark = (version << 12 | rem) >> i & 1
            put(n - 11 + i % 3, i // 3, dark); put(i // 3, n - 11 + i % 3, dark)

    def put_format(mask):
        rem = mask  # level M is 00, so the five format bits are the mask number
        for _ in range(10):
            rem = rem << 1 ^ (rem >> 9) * 0x537
        bit = lambda i: ((mask << 10 | rem) ^ 0x5412) >> i & 1
        for i in range(15):
            put(8, i if i < 6 else i + 1 if i < 8 else n - 15 + i, bit(i))
            put(n - 1 - i if i < 8 else 7 if i == 8 else 14 - i, 8, bit(i))
        put(8, n - 8, True)

    put_format(0)  # reserves its modules before the data goes in
    bits = [b >> i & 1 for b in data for i in range(7, -1, -1)]
    at = 0
    for right in range(n - 1, 0, -2):  # two columns at a time, up and down, skipping the timing column
        if right <= 6:
            right -= 1
        up = (right + 1) & 2 == 0
        for v in range(n):
            y = n - 1 - v if up else v
            for x in (right, right - 1):
                if not fixed[y][x] and at < len(bits):
                    m[y][x] = bits[at]
                    at += 1
    base, best = m, None
    for k, mask in enumerate(MASKS):
        m = [[v ^ (not fixed[y][x] and mask(x, y) == 0) for x, v in enumerate(row)] for y, row in enumerate(base)]
        put_format(k)
        score = penalty(m)
        if best is None or score < best[0]:
            best = score, m
    return best[1]


def svg(text, label, size=140):
    """The code as an inline SVG image with the white border scanners need."""
    rows = matrix(text)
    n = len(rows) + 8
    path = "".join(f"M{x + 4} {y + 4}h1v1h-1z" for y, row in enumerate(rows) for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {n} {n}" role="img" '
            f'aria-label="{label}" shape-rendering="crispEdges"><path fill="#fff" d="M0 0h{n}v{n}H0z"/><path d="{path}"/></svg>')

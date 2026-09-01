"""A byte-mode QR encoder, written out rather than depended on.

Pairing a phone with the dashboard needs one small square printed in a terminal, and
Radar's whole premise is that it runs with nothing installed and nothing dialled out.
A dependency for that would be a network call at install time and a package to keep
current; the encoder is a closed, specified algorithm, so it is simply here.

Scope is exactly what pairing needs: byte mode, error-correction level M, versions 1
to 9 - up to 182 bytes, where the URL it carries is around thirty. Anything longer
raises rather than silently truncating.

The specification is ISO/IEC 18004. The tables below are the parts of it that are
tables; everything else - generator polynomials, format and version bits, masking -
is computed, so there is less written down to get wrong.
"""

from __future__ import annotations

# version -> (error-correction codewords per block, [(block count, data codewords), ...])
# for error-correction level M. Blocks come in two sizes when a version's data
# codewords do not divide evenly among them.
_BLOCKS: dict[int, tuple[int, list[tuple[int, int]]]] = {
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
}

# Row/column centres of the alignment patterns. The last is always size - 7.
_ALIGNMENT: dict[int, list[int]] = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
    6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46],
}

_ERROR_CORRECTION_M = 0b00
_FORMAT_MASK = 0b101010000010010
_MODE_BYTE = 0b0100
_PAD = (0b11101100, 0b00010001)

MAX_BYTES = sum(count * size for count, size in _BLOCKS[9][1]) - 2


def encode(text: str) -> list[list[int]]:
    """The smallest QR matrix carrying `text`, as rows of 0 (light) and 1 (dark)."""
    data = text.encode("utf-8")
    version = _version_for(len(data))
    codewords = _interleave(_payload(data, version), version)
    matrix, functions = _skeleton(version)
    _place(matrix, functions, codewords)
    mask = min(range(8), key=lambda candidate: _penalty(_finish(matrix, functions, version, candidate)))
    return _finish(matrix, functions, version, mask)


def render(matrix: list[list[int]], quiet: int = 4, dark_terminal: bool = True) -> str:
    """Two matrix rows per text line, using half-block characters.

    A QR module is square and a character cell is not, so one module per cell prints a
    code twice as tall as it is wide, which many scanners refuse. Half blocks put two
    rows in one cell and keep it square.

    On a dark terminal the *light* modules are the ones that must be drawn, because the
    background is already dark; `dark_terminal=False` inverts that for a light theme.
    """
    size = len(matrix)
    blank = [0] * (size + 2 * quiet)
    padded = [list(blank) for _ in range(quiet)]
    padded += [[0] * quiet + row + [0] * quiet for row in matrix]
    padded += [list(blank) for _ in range(quiet)]
    if len(padded) % 2:
        padded.append(list(blank))
    glyphs = {(0, 0): "█", (0, 1): "▀", (1, 0): "▄", (1, 1): " "}
    if not dark_terminal:
        glyphs = {(1, 1): "█", (1, 0): "▀", (0, 1): "▄", (0, 0): " "}
    lines = []
    for index in range(0, len(padded), 2):
        top, bottom = padded[index], padded[index + 1]
        lines.append("".join(glyphs[top[column], bottom[column]] for column in range(len(top))))
    return "\n".join(lines)


def _version_for(length: int) -> int:
    for version, (_, blocks) in _BLOCKS.items():
        # Four bits of mode and eight of length precede the data, so a whole codeword
        # plus half of another is spent before any of it; two is the safe integer bound.
        if length <= sum(count * size for count, size in blocks) - 2:
            return version
    raise ValueError(f"{length} bytes does not fit a version 9 QR code (limit {MAX_BYTES})")


def _payload(data: bytes, version: int) -> list[int]:
    """Mode, length, data, terminator and padding, as data codewords."""
    capacity = sum(count * size for count, size in _BLOCKS[version][1])
    bits: list[int] = []
    _push(bits, _MODE_BYTE, 4)
    _push(bits, len(data), 8)  # versions 1-9 count bytes in eight bits
    for byte in data:
        _push(bits, byte, 8)
    _push(bits, 0, min(4, capacity * 8 - len(bits)))
    _push(bits, 0, -len(bits) % 8)
    codewords = [int("".join(str(bit) for bit in bits[index:index + 8]), 2) for index in range(0, len(bits), 8)]
    while len(codewords) < capacity:
        codewords.append(_PAD[(len(codewords) - len(bits) // 8) % 2])
    return codewords


def _push(bits: list[int], value: int, width: int) -> None:
    bits.extend((value >> shift) & 1 for shift in reversed(range(width)))


def _interleave(codewords: list[int], version: int) -> list[int]:
    """Split into blocks, add error correction, and interleave both halves column-wise.

    Interleaving is what lets the code survive a smudge: a damaged region then takes a
    few codewords from every block rather than destroying one block outright.
    """
    degree, layout = _BLOCKS[version]
    blocks: list[list[int]] = []
    offset = 0
    for count, size in layout:
        for _ in range(count):
            blocks.append(codewords[offset:offset + size])
            offset += size
    corrections = [_error_correction(block, degree) for block in blocks]
    result: list[int] = []
    for column in range(max(len(block) for block in blocks)):
        result += [block[column] for block in blocks if column < len(block)]
    for column in range(degree):
        result += [block[column] for block in corrections]
    return [(codeword >> shift) & 1 for codeword in result for shift in reversed(range(8))]


_EXPONENTS = [0] * 512
_LOGARITHMS = [0] * 256
_value = 1
for _index in range(255):
    _EXPONENTS[_index] = _value
    _LOGARITHMS[_value] = _index
    _value <<= 1
    if _value & 0x100:
        _value ^= 0x11D  # the QR field's primitive polynomial
for _index in range(255, 512):
    _EXPONENTS[_index] = _EXPONENTS[_index - 255]


def _multiply(left: int, right: int) -> int:
    if not left or not right:
        return 0
    return _EXPONENTS[_LOGARITHMS[left] + _LOGARITHMS[right]]


def generator_polynomial(degree: int) -> list[int]:
    """(x - a^0)(x - a^1)...(x - a^(degree-1)) over GF(256), highest power first."""
    polynomial = [1]
    for power in range(degree):
        shifted = [*polynomial, 0]
        for index, coefficient in enumerate(polynomial):
            shifted[index + 1] ^= _multiply(coefficient, _EXPONENTS[power])
        polynomial = shifted
    return polynomial


def _error_correction(block: list[int], degree: int) -> list[int]:
    """The Reed-Solomon remainder: the block's polynomial modulo the generator."""
    generator = generator_polynomial(degree)
    remainder = [0] * degree
    for codeword in block:
        factor = codeword ^ remainder[0]
        remainder = [*remainder[1:], 0]
        for index, coefficient in enumerate(generator[1:]):
            remainder[index] ^= _multiply(coefficient, factor)
    return remainder


def _skeleton(version: int) -> tuple[list[list[int]], list[list[bool]]]:
    """The finder, timing and alignment patterns, plus the cells data may not use."""
    size = 17 + 4 * version
    matrix = [[0] * size for _ in range(size)]
    functions = [[False] * size for _ in range(size)]

    def reserve(row: int, column: int, value: int) -> None:
        matrix[row][column] = value
        functions[row][column] = True

    for row, column in ((0, 0), (0, size - 7), (size - 7, 0)):
        for offset_row in range(-1, 8):
            for offset_column in range(-1, 8):
                near_row, near_column = row + offset_row, column + offset_column
                if not (0 <= near_row < size and 0 <= near_column < size):
                    continue
                # Concentric squares: dark at radius 0-1 and 3, light at 2 and outside.
                edge = max(abs(offset_row - 3), abs(offset_column - 3))
                reserve(near_row, near_column, int(edge != 2 and edge <= 3))
    centres = _ALIGNMENT[version]
    corners = {(centres[0], centres[0]), (centres[0], centres[-1]), (centres[-1], centres[0])} if centres else set()
    for row in centres:
        for column in centres:
            if (row, column) in corners:
                continue  # these three would sit on the finder patterns
            for offset_row in range(-2, 3):
                for offset_column in range(-2, 3):
                    edge = max(abs(offset_row), abs(offset_column))
                    reserve(row + offset_row, column + offset_column, int(edge != 1))
    for index in range(size):
        if not functions[6][index]:
            reserve(6, index, int(index % 2 == 0))
        if not functions[index][6]:
            reserve(index, 6, int(index % 2 == 0))
    reserve(size - 8, 8, 1)  # the dark module, set in every code
    for row, column in _format_cells(size):
        functions[row][column] = True
    if version >= 7:
        for index in range(18):
            functions[index // 3][size - 11 + index % 3] = True
            functions[size - 11 + index % 3][index // 3] = True
    return matrix, functions


def _format_cells(size: int) -> list[tuple[int, int]]:
    """Where each of the fifteen format bits sits, in both copies, least significant first.

    The two copies let a code whose top-left corner is damaged still be read from the
    strip beside the other two finders. Index modulo fifteen is the bit number.
    """
    beside_top_left = [(index, 8) for index in range(6)] + [(7, 8), (8, 8)]
    below_top_left = [(size - 15 + index, 8) for index in range(8, 15)]
    along_row_eight = [(8, size - 1 - index) for index in range(8)] + [(8, 7)] + [(8, 14 - index) for index in range(9, 15)]
    return beside_top_left + below_top_left + along_row_eight


def _place(matrix: list[list[int]], functions: list[list[bool]], bits: list[int]) -> None:
    """The zigzag: two columns at a time, upward then downward, from the bottom right."""
    size = len(matrix)
    index = 0
    upward = True
    column = size - 1
    while column > 0:
        if column == 6:
            column -= 1  # the vertical timing pattern is not a data column
        for step in range(size):
            row = size - 1 - step if upward else step
            for offset in (0, 1):
                if functions[row][column - offset]:
                    continue
                matrix[row][column - offset] = bits[index] if index < len(bits) else 0
                index += 1
        upward = not upward
        column -= 2


_MASKS = (
    lambda row, column: (row + column) % 2 == 0,
    lambda row, column: row % 2 == 0,
    lambda row, column: column % 3 == 0,
    lambda row, column: (row + column) % 3 == 0,
    lambda row, column: (row // 2 + column // 3) % 2 == 0,
    lambda row, column: (row * column) % 2 + (row * column) % 3 == 0,
    lambda row, column: ((row * column) % 2 + (row * column) % 3) % 2 == 0,
    lambda row, column: ((row + column) % 2 + (row * column) % 3) % 2 == 0,
)


def _finish(matrix: list[list[int]], functions: list[list[bool]], version: int, mask: int) -> list[list[int]]:
    """One masked candidate, with its format and version information written in."""
    condition = _MASKS[mask]
    result = [
        [cell ^ int(not functions[row][column] and condition(row, column)) for column, cell in enumerate(line)]
        for row, line in enumerate(matrix)
    ]
    size = len(result)
    format_bits = format_information(_ERROR_CORRECTION_M, mask)
    for position, (row, column) in enumerate(_format_cells(size)):
        result[row][column] = (format_bits >> (position % 15)) & 1
    if version >= 7:
        bits = version_information(version)
        for index in range(18):
            bit = (bits >> index) & 1
            result[index // 3][size - 11 + index % 3] = bit
            result[size - 11 + index % 3][index // 3] = bit
    return result


def format_information(error_correction: int, mask: int) -> int:
    """Fifteen bits: five of level and mask, ten of BCH, xored with the fixed mask."""
    data = error_correction << 3 | mask
    return (data << 10 | _remainder(data << 10, 0x537, 10)) ^ _FORMAT_MASK


def version_information(version: int) -> int:
    """Eighteen bits: six of version and twelve of BCH. Only versions 7 and up carry it."""
    return version << 12 | _remainder(version << 12, 0x1F25, 12)


def _remainder(value: int, generator: int, width: int) -> int:
    while value.bit_length() > width:
        value ^= generator << (value.bit_length() - generator.bit_length())
    return value


def _penalty(matrix: list[list[int]]) -> int:
    """The specification's four masking penalties; the lowest total picks the mask."""
    size = len(matrix)
    lines = [*matrix, *(list(column) for column in zip(*matrix))]
    score = sum(_run_penalty(line) for line in lines)
    score += sum(
        3
        for row in range(size - 1)
        for column in range(size - 1)
        if len({matrix[row][column], matrix[row][column + 1], matrix[row + 1][column], matrix[row + 1][column + 1]}) == 1
    )
    finder = [1, 0, 1, 1, 1, 0, 1]
    for line in lines:
        padded = [0] * 4 + line + [0] * 4
        for start in range(len(padded) - 10):
            window = padded[start:start + 11]
            if (window[:7] == finder and not any(window[7:])) or (window[4:] == finder and not any(window[:4])):
                score += 40
    dark = sum(sum(line) for line in matrix)
    return score + 10 * (abs(dark * 100 // (size * size) - 50) // 5)


def _run_penalty(line: list[int]) -> int:
    score = 0
    run = 1
    for index in range(1, len(line)):
        if line[index] == line[index - 1]:
            run += 1
            continue
        score += 3 + run - 5 if run >= 5 else 0
        run = 1
    return score + (3 + run - 5 if run >= 5 else 0)

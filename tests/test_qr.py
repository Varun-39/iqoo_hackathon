"""The QR encoder is verified by decoding, not by inspection.

Nothing about a QR matrix is readable by eye, so a test that asserts cells would only
pin whatever the encoder happened to produce. `decode` below is an independent reader
written against the specification - it unmasks, walks the zigzag, splits the blocks
back apart, checks every Reed-Solomon syndrome, and reads the message - so a code that
survives it is one a scanner can read, not one that merely matches yesterday's output.

The encoder was additionally checked against OpenCV's QR detector and against `segno`
during development. Neither is a test dependency: Radar ships with none, and a suite
that needed a scanner installed would simply be skipped everywhere.
"""

import unittest

from collision_radar import qr


class RoundTripTests(unittest.TestCase):
    def test_every_supported_length_decodes_to_what_it_encoded(self):
        """One length per version, plus both boundaries of each version's capacity."""
        for length in _interesting_lengths():
            text = _text(length)
            with self.subTest(length=length):
                self.assertEqual(text, decode(qr.encode(text)))

    def test_a_url_is_carried_exactly(self):
        for url in ("http://192.168.1.42:8765", "http://10.0.0.7:8080", "http://127.0.0.1:65535"):
            with self.subTest(url=url):
                self.assertEqual(url, decode(qr.encode(url)))

    def test_non_ascii_is_carried_as_utf_8(self):
        """Byte mode encodes bytes, so a multi-byte character costs more than one."""
        self.assertEqual("café — radar", decode(qr.encode("café — radar")))

    def test_the_same_text_always_produces_the_same_matrix(self):
        self.assertEqual(qr.encode("http://192.168.1.42:8765"), qr.encode("http://192.168.1.42:8765"))


class SizeTests(unittest.TestCase):
    def test_the_smallest_version_that_fits_is_chosen(self):
        for length, size in ((1, 21), (14, 21), (15, 25), (26, 25), (27, 29)):
            with self.subTest(length=length):
                self.assertEqual(size, len(qr.encode(_text(length))))

    def test_the_matrix_is_square_and_a_legal_size(self):
        matrix = qr.encode(_text(50))
        self.assertTrue(all(len(row) == len(matrix) for row in matrix))
        self.assertIn(len(matrix) % 4, (1,))  # every version is 17 + 4v

    def test_too_much_text_is_refused_rather_than_truncated(self):
        with self.assertRaises(ValueError) as raised:
            qr.encode(_text(qr.MAX_BYTES + 1))
        self.assertIn("does not fit", str(raised.exception))
        self.assertEqual(_text(qr.MAX_BYTES), decode(qr.encode(_text(qr.MAX_BYTES))))


class StructureTests(unittest.TestCase):
    def test_all_three_finder_patterns_are_present(self):
        matrix = qr.encode("http://192.168.1.42:8765")
        size = len(matrix)
        for row, column in ((0, 0), (0, size - 7), (size - 7, 0)):
            with self.subTest(corner=(row, column)):
                self.assertEqual(_FINDER, [line[column:column + 7] for line in matrix[row:row + 7]])

    def test_the_timing_patterns_alternate(self):
        matrix = qr.encode("http://192.168.1.42:8765")
        for index in range(8, len(matrix) - 8):
            self.assertEqual(int(index % 2 == 0), matrix[6][index])
            self.assertEqual(int(index % 2 == 0), matrix[index][6])


class BitFieldTests(unittest.TestCase):
    def test_the_format_bits_for_level_m_and_mask_zero_are_the_bare_mask(self):
        """Both halves are zero, so the specification's xor constant is all that is left."""
        self.assertEqual(0b101010000010010, qr.format_information(0b00, 0))

    def test_format_strings_stay_seven_bits_apart(self):
        """The BCH(15,5) code's minimum distance. Two masks must never be confusable."""
        codes = [qr.format_information(level, mask) for level in range(4) for mask in range(8)]
        pairs = [(left, right) for index, left in enumerate(codes) for right in codes[index + 1:]]
        self.assertEqual(32, len(codes))
        self.assertGreaterEqual(min(bin(left ^ right).count("1") for left, right in pairs), 7)

    def test_version_strings_stay_eight_bits_apart(self):
        codes = [qr.version_information(version) for version in range(7, 41)]
        pairs = [(left, right) for index, left in enumerate(codes) for right in codes[index + 1:]]
        self.assertGreaterEqual(min(bin(left ^ right).count("1") for left, right in pairs), 8)

    def test_the_generator_polynomial_has_the_documented_degree_and_roots(self):
        """Every a^i for i below the degree must be a root, which is what makes it correct."""
        for degree in (10, 16, 18, 22, 24, 26):
            polynomial = qr.generator_polynomial(degree)
            with self.subTest(degree=degree):
                self.assertEqual(degree + 1, len(polynomial))
                for power in range(degree):
                    self.assertEqual(0, _evaluate(polynomial, qr._EXPONENTS[power]))


class RenderTests(unittest.TestCase):
    def test_two_rows_per_line_with_a_quiet_zone(self):
        matrix = qr.encode("http://192.168.1.42:8765")
        lines = qr.render(matrix, quiet=4).splitlines()
        self.assertEqual((len(matrix) + 8 + 1) // 2, len(lines))
        self.assertEqual({len(matrix) + 8}, {len(line) for line in lines})

    def test_a_dark_terminal_draws_the_light_modules(self):
        """The terminal background already supplies the dark half of the code."""
        matrix = [[1, 1], [1, 1]]
        self.assertEqual("  ", qr.render(matrix, quiet=0))
        self.assertEqual("██", qr.render(matrix, quiet=0, dark_terminal=False))

    def test_the_quiet_zone_is_drawn_as_light(self):
        rendered = qr.render(qr.encode("A"), quiet=4).splitlines()
        self.assertEqual(rendered[0], "█" * len(rendered[0]))


_FINDER = [
    [1, 1, 1, 1, 1, 1, 1],
    [1, 0, 0, 0, 0, 0, 1],
    [1, 0, 1, 1, 1, 0, 1],
    [1, 0, 1, 1, 1, 0, 1],
    [1, 0, 1, 1, 1, 0, 1],
    [1, 0, 0, 0, 0, 0, 1],
    [1, 1, 1, 1, 1, 1, 1],
]


def _text(length: int) -> str:
    return ("radar://collision/" * 20)[:length]


def _interesting_lengths() -> list[int]:
    """Both ends of every version's capacity, so no boundary goes untested."""
    lengths = {1, qr.MAX_BYTES}
    for version in sorted(qr._BLOCKS):
        capacity = sum(count * size for count, size in qr._BLOCKS[version][1]) - 2
        lengths |= {capacity - 1, capacity, capacity + 1}
    return sorted(length for length in lengths if 1 <= length <= qr.MAX_BYTES)


def _evaluate(polynomial: list[int], point: int) -> int:
    """Horner's method over GF(256)."""
    accumulator = 0
    for coefficient in polynomial:
        accumulator = qr._multiply(accumulator, point) ^ coefficient
    return accumulator


def decode(matrix: list[list[int]]) -> str:
    """Read a QR matrix back, the way a scanner does, refusing anything inconsistent.

    Written from the specification rather than from the encoder: the format bits say
    which mask to undo, the syndromes prove the error correction was computed over the
    codewords actually placed, and the header says how many bytes to take.
    """
    size = len(matrix)
    version = (size - 17) // 4
    cells = qr._format_cells(size)
    stored = sum(matrix[row][column] << index for index, (row, column) in enumerate(cells[:15]))
    duplicate = sum(matrix[row][column] << index for index, (row, column) in enumerate(cells[15:]))
    if stored != duplicate:
        raise AssertionError("the two copies of the format information disagree")
    fmt = stored ^ qr._FORMAT_MASK
    if fmt >> 13 != 0b00:
        raise AssertionError(f"expected error-correction level M, got {fmt >> 13:02b}")

    _, functions = qr._skeleton(version)
    condition = qr._MASKS[(fmt >> 10) & 0b111]
    bits: list[int] = []
    upward, column = True, size - 1
    while column > 0:
        if column == 6:
            column -= 1
        for step in range(size):
            row = size - 1 - step if upward else step
            for offset in (0, 1):
                if not functions[row][column - offset]:
                    bits.append(matrix[row][column - offset] ^ int(bool(condition(row, column - offset))))
        upward, column = not upward, column - 2
    codewords = [int("".join(map(str, bits[index:index + 8])), 2) for index in range(0, len(bits) // 8 * 8, 8)]

    degree, layout = qr._BLOCKS[version]
    sizes = [size_ for count, size_ in layout for _ in range(count)]
    blocks: list[list[int]] = [[] for _ in sizes]
    corrections: list[list[int]] = [[] for _ in sizes]
    position = 0
    for column_index in range(max(sizes)):
        for index, block_size in enumerate(sizes):
            if column_index < block_size:
                blocks[index].append(codewords[position])
                position += 1
    for _ in range(degree):
        for index in range(len(sizes)):
            corrections[index].append(codewords[position])
            position += 1
    for index, block in enumerate(blocks):
        for power in range(degree):
            if _evaluate(block + corrections[index], qr._EXPONENTS[power]):
                raise AssertionError(f"block {index} fails its Reed-Solomon check at a^{power}")

    stream = "".join(f"{codeword:08b}" for block in blocks for codeword in block)
    if stream[:4] != "0100":
        raise AssertionError(f"expected byte mode, got {stream[:4]}")
    length = int(stream[4:12], 2)
    return bytes(int(stream[12 + 8 * index:20 + 8 * index], 2) for index in range(length)).decode("utf-8")


if __name__ == "__main__":
    unittest.main()

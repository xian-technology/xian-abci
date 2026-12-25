//! Query parameters follow Python 3.14 int(text) in base ten. Keep these
//! Unicode 16.0 decimal digits separate from VM execution's frozen profile.
//! Generated with [i for i in range(0x110000) if unicodedata.decimal(chr(i), -1) == 0].
const ZEROS: &[u32] = &[
    0x30, 0x660, 0x6F0, 0x7C0, 0x966, 0x9E6, 0xA66, 0xAE6, 0xB66, 0xBE6, 0xC66, 0xCE6, 0xD66,
    0xDE6, 0xE50, 0xED0, 0xF20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0, 0x1A80, 0x1A90,
    0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0, 0xFF10,
    0x104A0, 0x10D30, 0x10D40, 0x11066, 0x110F0, 0x11136, 0x111D0, 0x112F0, 0x11450, 0x114D0,
    0x11650, 0x116C0, 0x116D0, 0x116DA, 0x11730, 0x118E0, 0x11950, 0x11BF0, 0x11C50, 0x11D50,
    0x11DA0, 0x11F50, 0x16130, 0x16A60, 0x16AC0, 0x16B50, 0x16D70, 0x1CCF0, 0x1D7CE, 0x1D7D8,
    0x1D7E2, 0x1D7EC, 0x1D7F6, 0x1E140, 0x1E2F0, 0x1E4F0, 0x1E5F1, 0x1E950, 0x1FBF0,
];

/// Contracting raises Python's own limit of 4300 digits for the whole process.
const MAX_DIGITS: usize = 8192;

fn digit(ch: char) -> Option<char> {
    if ch.is_ascii() {
        return ch.is_ascii_digit().then_some(ch);
    }
    let code = u32::from(ch);
    let index = ZEROS.partition_point(|zero| *zero <= code);
    char::from_digit(code - ZEROS[index - 1], 10)
}

/// Keep every digit, including leading zeroes, until Python's limit is applied.
pub(super) fn decimal(s: &str) -> Option<String> {
    let raw = s.trim();
    let digits = raw.strip_prefix(['+', '-']).unwrap_or(raw);
    let mut out = String::new();
    if raw.starts_with('-') {
        out.push('-');
    }
    let sign_len = out.len();
    let mut after_digit = false;
    for ch in digits.chars() {
        if ch == '_' && after_digit {
            after_digit = false;
        } else {
            out.push(digit(ch)?);
            if out.len() - sign_len > MAX_DIGITS {
                return None;
            }
            after_digit = true;
        }
    }
    after_digit.then_some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn signs_whitespace_and_digit_separators() {
        assert_eq!(decimal("\u{2003}+０_٤\n").as_deref(), Some("04"));
        assert_eq!(decimal(" -1_000 ").as_deref(), Some("-1000"));
        for malformed in [
            "", "+", "_1", "1_", "1__0", "+_1", "1 0", "1.0", "²", "½", "--2", "−1", "0x4",
            "\u{1c}4",
        ] {
            assert_eq!(decimal(malformed), None, "{malformed:?}");
        }
    }

    #[test]
    fn unicode_sixteen_decimal_digits_and_the_limit_of_the_python_application() {
        assert_eq!(decimal("\u{10d44}\u{1e5f5}").as_deref(), Some("44"));
        assert_eq!(
            decimal(&format!("-{}0", "0_".repeat(8191))).unwrap().len(),
            8193
        );
        assert!(decimal(&"0".repeat(8193)).is_none());
    }
}

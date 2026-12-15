//! Small helpers that reproduce Python built-ins the brain relies on, so
//! results match the Python code exactly.

/// Python's `round(x)`: half to even (`round(2.5) == 2`).
pub fn round_half_even(x: f64) -> f64 {
    let r = x.round();
    if (x - x.trunc()).abs() == 0.5 && r % 2.0 != 0.0 {
        r - x.signum()
    } else {
        r
    }
}

/// `round(x)` as an integer.
pub fn py_round(x: f64) -> i64 {
    round_half_even(x) as i64
}

/// Python's `round(x, 1)` for display values (one decimal).
pub fn py_round1(x: f64) -> f64 {
    // Python rounds the exact binary value; formatting through `{:.1}` does the
    // same (correctly rounded), which plain `(x*10).round()/10` does not.
    format!("{x:.1}").parse().unwrap_or(x)
}

/// Python's `str.isprintable()` for one character: not a control, format,
/// surrogate, private-use or separator character (the ASCII space is fine).
/// Unassigned code points (category Cn) are treated as printable here; the
/// brain only ever sees them in model or app text, where the difference does
/// not change a decision.
pub fn is_printable_char(c: char) -> bool {
    if c == ' ' {
        return true;
    }
    if c.is_control() || c.is_whitespace() {
        return false;
    }
    let u = c as u32;
    !matches!(u,
        0x00AD | 0x0600..=0x0605 | 0x061C | 0x06DD | 0x070F | 0x0890..=0x0891 | 0x08E2 | 0x180E
        | 0x200B..=0x200F | 0x2028..=0x202E | 0x2060..=0x2064 | 0x2066..=0x206F | 0xFEFF
        | 0xFFF9..=0xFFFB | 0x110BD | 0x110CD | 0x13430..=0x1343F | 0x1BCA0..=0x1BCA3
        | 0x1D173..=0x1D17A | 0xE0001 | 0xE0020..=0xE007F
        | 0xE000..=0xF8FF | 0xF0000..=0xFFFFD | 0x100000..=0x10FFFD)
}

pub fn is_printable(s: &str) -> bool {
    s.chars().all(is_printable_char)
}

/// Python's `str.split()` with no argument.
pub fn split_ws(s: &str) -> Vec<&str> {
    s.split(is_py_space).filter(|t| !t.is_empty()).collect()
}

/// Whitespace as Python's `str.split()` and `str.strip()` see it.
pub fn is_py_space(c: char) -> bool {
    c.is_whitespace() || matches!(c as u32, 0x1C..=0x1F)
}

/// Python's `str.strip()`.
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_py_space)
}

/// Number of characters (Python `len` on str).
pub fn clen(s: &str) -> usize {
    s.chars().count()
}

/// First `n` characters (Python `s[:n]`).
pub fn take(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}


/// Python's `repr()` of a str, as error messages quote user text with `!r`.
pub fn repr(s: &str) -> String {
    let q = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(q);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == q => {
                out.push('\\');
                out.push(c);
            }
            c if is_printable_char(c) => out.push(c),
            c => {
                let u = c as u32;
                if u < 0x100 {
                    out.push_str(&format!("\\x{u:02x}"));
                } else if u < 0x10000 {
                    out.push_str(&format!("\\u{u:04x}"));
                } else {
                    out.push_str(&format!("\\U{u:08x}"));
                }
            }
        }
    }
    out.push(q);
    out
}

static DIGIT: std::sync::LazyLock<fancy_regex::Regex> =
    std::sync::LazyLock::new(|| fancy_regex::Regex::new(r"^\d$").expect("valid pattern"));

fn is_decimal(c: char) -> bool {
    DIGIT.is_match(c.encode_utf8(&mut [0; 4])).unwrap_or(false)
}

/// The value of a Unicode decimal digit (`\d`), as Python's `int()` and
/// `float()` read it. Unicode encodes every script's digits 0-9 as one
/// contiguous run, so the value is the position in that run.
pub fn digit_value(c: char) -> Option<u32> {
    if c.is_ascii_digit() {
        return c.to_digit(10);
    }
    if !is_decimal(c) {
        return None;
    }
    let mut steps = 0;
    let mut cp = c as u32;
    while let Some(prev) = cp.checked_sub(1).and_then(char::from_u32) {
        if !is_decimal(prev) {
            break;
        }
        steps += 1;
        cp -= 1;
    }
    Some(steps % 10)
}

/// `s` with every Unicode decimal digit replaced by its ASCII digit.
pub fn ascii_digits(s: &str) -> String {
    s.chars().map(|c| digit_value(c).and_then(|d| char::from_digit(d, 10)).unwrap_or(c)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rounding_matches_python() {
        assert_eq!(py_round(2.5), 2);
        assert_eq!(py_round(3.5), 4);
        assert_eq!(py_round(-2.5), -2);
        assert_eq!(py_round(10.4), 10);
        assert_eq!(py_round(-0.6), -1);
    }

    #[test]
    fn printable() {
        assert!(is_printable("hello world é 漢"));
        assert!(!is_printable("a\tb"));
        assert!(!is_printable("a\u{200b}b"));
        assert!(!is_printable("a\u{a0}b"));
    }
}

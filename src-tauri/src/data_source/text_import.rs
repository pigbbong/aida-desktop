use encoding_rs::{EUC_KR, UTF_16BE, UTF_16LE};
use std::borrow::Cow;

use super::TextEncoding;

pub(super) fn reject_non_delimited_encoding(
    requested_encoding: &TextEncoding,
) -> Result<(), String> {
    if *requested_encoding != TextEncoding::Auto {
        return Err(
            "Text encoding can be selected only for local CSV or TSV Data Sources.".to_string(),
        );
    }
    Ok(())
}

pub(super) fn auto_encoding_candidates(bytes: &[u8]) -> Vec<TextEncoding> {
    if bytes.starts_with(&[0xef, 0xbb, 0xbf]) {
        return vec![TextEncoding::Utf8];
    }
    if bytes.starts_with(&[0xff, 0xfe]) {
        return vec![TextEncoding::Utf16Le];
    }
    if bytes.starts_with(&[0xfe, 0xff]) {
        return vec![TextEncoding::Utf16Be];
    }
    vec![TextEncoding::Utf8, TextEncoding::Cp949]
}

/// 구분자 구조를 알아낼 만큼의 완전한 물리 줄만 decode한다.
/// 표본 기록 뒤의 잘못된 바이트는 일부러 남겨 두어 나중에 엄격한
/// 미리 보기/실행 decoder가 보고하게 한다.
pub(super) fn delimited_probe_text(bytes: &[u8], encoding: &TextEncoding) -> Option<String> {
    if matches!(encoding, TextEncoding::Utf16Le | TextEncoding::Utf16Be) {
        return decode_text(bytes, encoding)
            .ok()
            .map(|text| text.into_owned());
    }
    let mut output = String::new();
    let mut non_empty_lines = 0_usize;
    for raw_line in bytes.split_inclusive(|byte| *byte == b'\n') {
        let line = decode_text(raw_line, encoding).ok()?;
        if !line.trim().is_empty() {
            non_empty_lines += 1;
        }
        output.push_str(&line);
        if non_empty_lines >= 8 {
            return Some(output);
        }
    }
    (non_empty_lines > 0).then_some(output)
}

pub(super) fn resolve_text_encoding(
    bytes: &[u8],
    requested: &TextEncoding,
) -> Result<TextEncoding, String> {
    match requested {
        TextEncoding::Auto => {
            if bytes.starts_with(&[0xef, 0xbb, 0xbf]) {
                return Ok(TextEncoding::Utf8);
            }
            if bytes.starts_with(&[0xff, 0xfe]) {
                return Ok(TextEncoding::Utf16Le);
            }
            if bytes.starts_with(&[0xfe, 0xff]) {
                return Ok(TextEncoding::Utf16Be);
            }
            if std::str::from_utf8(bytes).is_ok() {
                return Ok(TextEncoding::Utf8);
            }
            let (_, _, had_errors) = EUC_KR.decode(bytes);
            if !had_errors {
                // WHATWG의 EUC-KR decoder는 Windows CP949 확장을 포함한다.
                // AUTO는 널리 호환되는 구체적 형식으로 CP949를 기록한다.
                return Ok(TextEncoding::Cp949);
            }
            Err("The local text file encoding could not be detected. Choose UTF-8, CP949, EUC-KR, UTF-16 LE, or UTF-16 BE.".to_string())
        }
        TextEncoding::Utf8 => {
            std::str::from_utf8(bytes)
                .map_err(|_| "The local text file is not valid UTF-8.".to_string())?;
            Ok(TextEncoding::Utf8)
        }
        TextEncoding::Cp949 | TextEncoding::EucKr => {
            let (_, _, had_errors) = EUC_KR.decode(bytes);
            if had_errors {
                return Err("The local text file is not valid CP949/EUC-KR text.".to_string());
            }
            Ok(requested.clone())
        }
        TextEncoding::Utf16Le => {
            if bytes.len() % 2 != 0 {
                return Err("The local text file is not valid UTF-16 LE text.".to_string());
            }
            Ok(TextEncoding::Utf16Le)
        }
        TextEncoding::Utf16Be => {
            if bytes.len() % 2 != 0 {
                return Err("The local text file is not valid UTF-16 BE text.".to_string());
            }
            Ok(TextEncoding::Utf16Be)
        }
    }
}

pub(super) fn decode_text<'a>(
    bytes: &'a [u8],
    encoding: &TextEncoding,
) -> Result<Cow<'a, str>, String> {
    let (text, _, had_errors) = match encoding {
        TextEncoding::Utf8 => {
            return std::str::from_utf8(bytes)
                .map(Cow::Borrowed)
                .map_err(|_| "The local text file is not valid UTF-8.".to_string())
        }
        TextEncoding::Cp949 | TextEncoding::EucKr => EUC_KR.decode(bytes),
        TextEncoding::Utf16Le => UTF_16LE.decode(bytes),
        TextEncoding::Utf16Be => UTF_16BE.decode(bytes),
        TextEncoding::Auto => return Err("Text decoding requires a resolved encoding.".to_string()),
    };
    if had_errors {
        return Err(
            "The local text file contains invalid byte sequences for its selected encoding."
                .to_string(),
        );
    }
    Ok(text)
}

pub(super) fn split_delimited(line: &str, delimiter: char) -> Option<Vec<String>> {
    let mut values = Vec::new();
    let mut value = String::new();
    let mut in_quotes = false;
    let mut characters = line.chars().peekable();
    while let Some(character) = characters.next() {
        match character {
            '"' if in_quotes && characters.peek() == Some(&'"') => {
                value.push('"');
                characters.next();
            }
            '"' => in_quotes = !in_quotes,
            character if character == delimiter && !in_quotes => {
                values.push(value.trim().to_string());
                value.clear();
            }
            _ => value.push(character),
        }
    }
    if in_quotes {
        return None;
    }
    values.push(value.trim().to_string());
    Some(values)
}

//! A value on its way to the server and back: one of SQLite's five storage
//! classes on the engine's side, a TDS type on the server's.

use std::borrow::Cow;

use aloelite_core::{FsError, Result};
use rusqlite::types::Value;
use tiberius::{ColumnData, ColumnType, Query};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The code page the driver reads a `varchar` column in. The store's text
/// columns are UTF-8 (`Latin1_General_100_BIN2_UTF8`), which the driver
/// does not know of: it reads their bytes as this page, the collation's
/// own before UTF-8. Every byte has a character in it, so [`reading`] gets
/// the bytes back and reads them as what they are.
pub const VARCHAR_PAGE: &encoding_rs::Encoding = encoding_rs::WINDOWS_1252;

/// The column types whose text arrives through [`VARCHAR_PAGE`].
pub const VARCHAR_TYPES: &[ColumnType] = &[
    ColumnType::BigVarChar,
    ColumnType::BigChar,
    ColumnType::Text,
];

/// Bind `value` as the next numbered parameter of `query`. Text goes as
/// nvarchar, which is what the statements compare against. A NULL has no
/// type of its own and the server wants one: it goes as varbinary, the one
/// type the server converts unasked to every column type the store has.
pub fn bind<'a>(query: &mut Query<'a>, value: &'a Value) {
    match value {
        Value::Null => query.bind(Option::<Cow<'a, [u8]>>::None),
        Value::Integer(v) => query.bind(*v),
        Value::Real(v) => query.bind(*v),
        Value::Text(v) => query.bind(Cow::Borrowed(v.as_str())),
        Value::Blob(v) => query.bind(Cow::Borrowed(v.as_slice())),
    }
}

/// A column value as the engine reads it.
pub fn reading(value: ColumnData<'static>, column: ColumnType) -> Result<Value> {
    Ok(match value {
        ColumnData::U8(v) => integer(v),
        ColumnData::I16(v) => integer(v),
        ColumnData::I32(v) => integer(v),
        ColumnData::I64(v) => integer(v),
        ColumnData::Bit(v) => integer(v),
        ColumnData::F32(v) => v.map_or(Value::Null, |v| Value::Real(f64::from(v))),
        ColumnData::F64(v) => v.map_or(Value::Null, Value::Real),
        ColumnData::String(None) | ColumnData::Binary(None) | ColumnData::Numeric(None) => {
            Value::Null
        }
        ColumnData::String(Some(text)) if VARCHAR_TYPES.contains(&column) => {
            Value::Text(utf8(text.into_owned()))
        }
        ColumnData::String(Some(text)) => Value::Text(text.into_owned()),
        ColumnData::Binary(Some(bytes)) => Value::Blob(bytes.into_owned()),
        // a sum or an average the server widened; the engine expects the
        // integer SQLite gives where there is no fraction
        ColumnData::Numeric(Some(number)) if number.scale() == 0 => Value::Integer(
            i64::try_from(number.value())
                .map_err(|_| FsError::internal("a numeric value too large for the engine"))?,
        ),
        ColumnData::Numeric(Some(number)) => Value::Real(f64::from(number)),
        other => {
            return Err(FsError::internal(format!(
                "a column value has no reading here: {other:?}"
            )));
        }
    })
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

fn integer<T: Into<i64>>(value: Option<T>) -> Value {
    value.map_or(Value::Null, |v| Value::Integer(v.into()))
}

/// `text` as the UTF-8 its bytes were before the driver read them through
/// VARCHAR_PAGE. Text that was not UTF-8 (a column of another collation)
/// is what the driver made of it.
fn utf8(text: String) -> String {
    if text.is_ascii() {
        return text;
    }
    let (bytes, _, lost) = VARCHAR_PAGE.encode(&text);
    if lost {
        return text;
    }
    match String::from_utf8(bytes.into_owned()) {
        Ok(read) => read,
        Err(_) => text,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn text_read_through_the_code_page_is_read_again_as_utf8() {
        for name in [
            "plain",
            "naïve café",
            "日本語",
            "🙂 \u{81}\u{9d}",
            "a\u{7f}\u{80}",
        ] {
            let (misread, _, _) = VARCHAR_PAGE.decode(name.as_bytes());
            assert_eq!(utf8(misread.into_owned()), name);
        }
    }

    #[test]
    fn text_that_was_not_utf8_is_left_as_the_driver_read_it() {
        // "é" alone in a Latin-1 column: one byte, not UTF-8
        assert_eq!(utf8("é".to_owned()), "é");
    }
}

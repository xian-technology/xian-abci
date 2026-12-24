//! Request parameters. A parsed JSON value can take many times the memory of its
//! text, so only a few flat values are kept.
use std::fmt;

use serde::Deserialize;
use serde::de::{Deserializer, Error, MapAccess, Visitor};
use serde_json::{Map, Value};

const MAX_PARAMS: usize = 16;

pub(super) type Params = Map<String, Value>;

/// Parameters as clients send them.
#[derive(Default)]
pub(super) struct FlatParams(pub Params);

impl<'de> Deserialize<'de> for FlatParams {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_map(ParamsVisitor)
    }
}

struct ParamsVisitor;

impl<'de> Visitor<'de> for ParamsVisitor {
    type Value = FlatParams;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "at most {MAX_PARAMS} named parameters")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut entries: A) -> Result<FlatParams, A::Error> {
        let mut params = Params::new();
        while let Some((name, Scalar(value))) = entries.next_entry()? {
            if params.len() == MAX_PARAMS {
                return Err(A::Error::custom("too many parameters"));
            }
            params.insert(name, value);
        }
        Ok(FlatParams(params))
    }
}

/// A JSON value without nested values.
#[derive(Default)]
pub(super) struct Scalar(pub Value);

impl<'de> Deserialize<'de> for Scalar {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(ScalarVisitor)
    }
}

struct ScalarVisitor;

impl Visitor<'_> for ScalarVisitor {
    type Value = Scalar;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a string, number, boolean or null")
    }

    fn visit_unit<E>(self) -> Result<Scalar, E> {
        Ok(Scalar(Value::Null))
    }

    fn visit_bool<E>(self, value: bool) -> Result<Scalar, E> {
        Ok(Scalar(value.into()))
    }

    fn visit_i64<E>(self, value: i64) -> Result<Scalar, E> {
        Ok(Scalar(value.into()))
    }

    fn visit_u64<E>(self, value: u64) -> Result<Scalar, E> {
        Ok(Scalar(value.into()))
    }

    fn visit_f64<E>(self, value: f64) -> Result<Scalar, E> {
        Ok(Scalar(value.into()))
    }

    fn visit_str<E>(self, value: &str) -> Result<Scalar, E> {
        Ok(Scalar(value.into()))
    }

    fn visit_string<E>(self, value: String) -> Result<Scalar, E> {
        Ok(Scalar(value.into()))
    }
}

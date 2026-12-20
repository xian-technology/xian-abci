use super::{Context, V, dict, int, submitted, text};
use xian_vm_core::lmdb_env::MAX_STORAGE_KEY_BYTES;

mod cursor;
const MAX_ARCHIVE_SCAN: usize = 1000;
const MAX_LEGACY_CONTRACTS: usize = 100;

struct Record {
    name: String,
    date: Option<String>,
    source: bool,
}

impl Record {
    fn value(self, ctx: &Context<'_>) -> Result<V, String> {
        let developer = ctx.get(&format!("{}.__developer__", self.name))?;
        Ok(dict([
            ("name", text(self.name)),
            ("submitted_at", self.date.map_or(V::None, text)),
            ("developer", developer),
            ("has_source", V::Bool(self.source)),
        ]))
    }
}

fn items(ctx: &Context<'_>, records: impl Iterator<Item = Record>) -> Result<V, String> {
    records
        .map(|r| r.value(ctx))
        .collect::<Result<_, _>>()
        .map(V::List)
}

pub(super) fn listing(ctx: &Context<'_>) -> Result<V, String> {
    let (limit, offset) = ctx.pagination();
    let (mut records, following) = names(ctx, MAX_LEGACY_CONTRACTS + 1, None)?;
    if following.is_some() || records.len() > MAX_LEGACY_CONTRACTS {
        return Err("Contract archive exceeds one bounded lookup; use /contracts_page.".into());
    }
    let param = |name| ctx.params.get(name).copied().unwrap_or("").trim();
    let by_name = param("sort").eq_ignore_ascii_case("name");
    let asc = param("order").eq_ignore_ascii_case("asc");
    let key = |r: &Record| {
        let name = r.name.to_lowercase();
        let date = r.date.clone().unwrap_or_default();
        if by_name { (name, date) } else { (date, name) }
    };
    if asc {
        records.sort_by_cached_key(key);
    } else {
        records.sort_by_cached_key(|r| std::cmp::Reverse(key(r)));
    }
    let total = records.len();
    Ok(dict([
        (
            "items",
            items(ctx, records.into_iter().skip(offset).take(limit))?,
        ),
        ("total", int(total as i128)),
        ("limit", int(limit as i128)),
        ("offset", ctx.offset()),
        ("sort", text(if by_name { "name" } else { "submitted_at" })),
        ("order", text(if asc { "asc" } else { "desc" })),
    ]))
}

pub(super) fn page(ctx: &Context<'_>) -> Result<V, String> {
    let after = ctx
        .params
        .get("after")
        .filter(|s| !s.is_empty())
        .map(|s| cursor::parse(s))
        .transpose()?;
    let limit = ctx.bounded("limit", 25, 1, 100);
    let (records, following) = names(ctx, limit, after)?;
    Ok(dict([
        ("items", items(ctx, records.into_iter())?),
        ("next_after", following.map_or(V::None, text)),
        ("limit", int(limit as i128)),
        ("sort", text("name")),
        ("order", text("asc")),
    ]))
}

fn next(ctx: &Context<'_>, after: Option<&str>) -> Result<Option<String>, String> {
    // '/' sorts after '.' and before identifier suffixes. A maximal key
    // cannot have children and must itself be excluded from an inclusive seek.
    let mut seek = after.unwrap_or_default().to_owned();
    if after.is_some() && seek.len() < MAX_STORAGE_KEY_BYTES {
        seek.push('/');
    }
    let mut name = None;
    ctx.scan(&seek, |key, _| {
        if key == seek {
            return true;
        }
        name = Some(key.split('.').next().unwrap_or_default().to_owned());
        false
    })?;
    Ok(name)
}

fn names(
    ctx: &Context<'_>,
    limit: usize,
    mut after: Option<String>,
) -> Result<(Vec<Record>, Option<String>), String> {
    let mut records = Vec::new();
    for _ in 0..MAX_ARCHIVE_SCAN {
        let Some(name) = next(ctx, after.as_deref())? else {
            return Ok((records, None));
        };
        if let Some(record) = record(ctx, &name)? {
            records.push(record);
        }
        after = Some(name);
        if records.len() == limit {
            let following = next(ctx, after.as_deref())?.and(after);
            return Ok((records, following));
        }
    }
    Ok((records, after))
}

fn record(ctx: &Context<'_>, name: &str) -> Result<Option<Record>, String> {
    let present = |field: &str| {
        let key = format!("{name}.__{field}__");
        if key.len() > MAX_STORAGE_KEY_BYTES {
            return Ok(false);
        }
        ctx.view.contains(&key).map_err(|_| String::new())
    };
    let source = present("source")?;
    if source || present("xian_ir_v1")? {
        Ok(Some(Record {
            name: name.to_owned(),
            date: submitted(ctx, name)?,
            source,
        }))
    } else {
        Ok(None)
    }
}

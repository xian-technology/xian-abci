use super::{Context, V, dict, text};
use serde_json::Value;

mod source;

#[derive(Default)]
struct Metadata {
    methods: Vec<V>,
    variables: Vec<V>,
    hashes: Vec<V>,
}

impl Metadata {
    fn storage(&mut self, kind: &str, name: &str) {
        let target = match kind {
            "Variable" => &mut self.variables,
            "Hash" => &mut self.hashes,
            _ => return,
        };
        target.push(text(name.strip_prefix("__").unwrap_or(name)));
    }

    fn method(&mut self, name: &str, arguments: impl Iterator<Item = V>) {
        if !name.starts_with("__") {
            self.methods.push(dict([
                ("name", text(name)),
                ("arguments", V::List(arguments.collect())),
            ]));
        }
    }

    fn load_methods(&mut self, ir: &Value) -> Result<(), String> {
        for function in entries(ir, "functions")? {
            if let Some(name) = function["name"]
                .as_str()
                .filter(|name| !name.starts_with("__"))
            {
                let args = entries(function, "parameters")?.iter().filter_map(|arg| {
                    Some(argument(arg["name"].as_str()?, arg["annotation"].as_str()))
                });
                self.method(name, args);
            }
        }
        Ok(())
    }

    fn load_storage(&mut self, ir: &Value) -> Result<(), String> {
        for item in entries(ir, "global_declarations")? {
            if item["node"] == "storage_decl"
                && let (Some(kind), Some(name)) =
                    (item["storage_type"].as_str(), item["name"].as_str())
            {
                self.storage(kind, name);
            }
        }
        Ok(())
    }

    fn value(self, methods: bool) -> V {
        if methods {
            dict([("methods", V::List(self.methods))])
        } else {
            dict([
                ("variables", V::List(self.variables)),
                ("hashes", V::List(self.hashes)),
            ])
        }
    }
}

fn entries<'a>(ir: &'a Value, key: &str) -> Result<&'a [Value], String> {
    match ir.get(key) {
        Some(Value::Array(entries)) => Ok(entries),
        Some(Value::String(_) | Value::Object(_)) | None => Ok(&[]),
        _ => Err(String::new()),
    }
}

fn argument(name: &str, annotation: Option<&str>) -> V {
    match annotation {
        Some(kind) => dict([("name", text(name)), ("type", text(kind))]),
        None => dict([("name", text(name))]),
    }
}

pub(super) fn describe(ctx: &Context<'_>) -> Result<V, String> {
    let methods = ctx.route == "contract_methods";
    if let V::String(raw) = ctx.get(&format!("{}.__xian_ir_v1__", ctx.key))?
        && let Ok(ir @ Value::Object(_)) = serde_json::from_str(&raw)
    {
        return from_ir(&ir, methods);
    }
    match ctx.get(&format!("{}.__source__", ctx.key))? {
        V::None => Ok(V::None),
        V::String(raw) => Ok(source::parse(ctx.key, raw)?.value(methods)),
        _ => Err(String::new()),
    }
}

fn from_ir(ir: &Value, methods: bool) -> Result<V, String> {
    let mut data = Metadata::default();
    if methods {
        data.load_methods(ir)?;
    } else {
        data.load_storage(ir)?;
    }
    Ok(data.value(methods))
}

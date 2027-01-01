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
        self.methods.push(dict([
            ("name", text(name)),
            ("arguments", V::List(arguments.collect())),
        ]));
    }

    /// Only what a transaction can call: neither helpers nor the constructor.
    fn load_methods(&mut self, ir: &Value) -> Result<(), String> {
        for function in entries(ir, "functions")? {
            if function["visibility"] == "export"
                && let Some(name) = function["name"].as_str()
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

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn source_methods_only_list_module_exports_with_all_callable_parameters() {
        let source = r#"
def helper():
    @export
    def inner():
        return 0

@export
def add(base: int, *history: int, amount: int, unit: str = "USD", **extra: int):
    return base + amount
"#;
        let parsed = source::parse("con_counter", source.into()).unwrap();
        let ir = json!({"functions": [{
            "name": "add", "visibility": "export", "parameters": [
                {"name": "base", "annotation": "int"},
                {"name": "history", "annotation": "int"},
                {"name": "amount", "annotation": "int"},
                {"name": "unit", "annotation": "str"},
                {"name": "extra", "annotation": "int"}
            ]
        }]});
        assert_eq!(parsed.value(true), from_ir(&ir, true).unwrap());
    }

    #[test]
    fn keyword_annotations_keep_the_same_depth_limit_as_source_metadata_in_python() {
        let nested = format!("{}int{}", "list[".repeat(16), "]".repeat(16));
        let source =
            format!("@export\ndef check(*, within: {nested}, beyond: list[{nested}]):\n    pass\n");
        let parsed = source::parse("con_counter", source).unwrap();
        let args = V::List(vec![
            argument("within", Some(&nested)),
            argument("beyond", None),
        ]);
        let method = dict([("name", text("check")), ("arguments", args)]);
        assert_eq!(
            parsed.value(true),
            dict([("methods", V::List(vec![method]))])
        );
    }

    #[test]
    fn source_storage_includes_late_declarations_but_not_local_assignments() {
        let source = "accounts = Hash()\n\ndef helper():\n    local = Variable()\n\n\
            total = Variable()\nledger = Hash()\n";
        let parsed = source::parse("con_counter", source.into()).unwrap();
        let expected = dict([
            ("variables", V::List(vec![text("total")])),
            ("hashes", V::List(vec![text("accounts"), text("ledger")])),
        ]);
        assert_eq!(parsed.value(false), expected);
    }

    #[test]
    fn methods_are_those_a_transaction_can_call() {
        let ir = json!({"functions": [
            {"name": "seed", "visibility": "construct"},
            {"name": "helper", "visibility": "private"},
            {"name": "plain", "visibility": "export"},
            {"name": "checked", "visibility": "export"},
        ]});
        let source = "@construct\ndef seed():\n    pass\n\ndef helper():\n    pass\n\n\
            @export\ndef plain():\n    pass\n\n@export(typecheck=True)\ndef checked():\n    pass\n";
        let parsed = source::parse("con_x", source.into()).unwrap();
        let method = |name| dict([("name", text(name)), ("arguments", V::List(vec![]))]);
        let callable = dict([("methods", V::List(vec![method("plain"), method("checked")]))]);
        assert_eq!(from_ir(&ir, true).unwrap(), callable);
        assert_eq!(parsed.value(true), callable);
    }
}

//! Source-only archives have no IR for introspection. Parse contract syntax
//! without compiling or executing it, matching contracting.compilation.parser.
use super::{Metadata, argument};
use crate::receipt::text::quoted;
use xian_compiler_core::{
    SourceUnit, SyntaxExpression as Expr, SyntaxStatement as Stmt, parse_to_syntax,
    syntax::{SyntaxConstant as Constant, SyntaxParameterKind},
};

pub(super) fn parse(name: &str, raw: String) -> Result<Metadata, String> {
    let mut result = Metadata::default();
    if raw.trim().is_empty() {
        return Ok(result);
    }
    let unit = SourceUnit::new(name, raw).map_err(|_| String::new())?;
    let module = parse_to_syntax(&unit).map_err(|_| String::new())?;
    for stmt in &module.body {
        if matches!(stmt, Stmt::FunctionDef { .. }) {
            break;
        }
        if let Stmt::Assign { targets, value, .. } = stmt
            && let Some(Expr::Name { id, .. }) = targets.first()
            && let Some(kind) = constructor(value)
        {
            result.storage(kind, id);
        }
    }
    methods(&mut result, &module.body);
    Ok(result)
}

fn constructor(value: &Expr) -> Option<&str> {
    let Expr::Call { func, args, .. } = value else {
        return None;
    };
    let Expr::Name { id, .. } = &**func else {
        return None;
    };
    if id != "__xian_orm_declaration__" {
        return Some(id);
    }
    match args.as_slice() {
        [Expr::Name { id, .. }, _, _, ..] => Some(id),
        _ => None,
    }
}

fn is_export(decorator: &Expr) -> bool {
    let target = match decorator {
        Expr::Call { func, .. } => func,
        other => other,
    };
    matches!(target, Expr::Name { id, .. } if id == "export")
}

// ast.walk enumerates functions breadth-first.
fn methods(output: &mut Metadata, body: &[Stmt]) {
    let mut queue = std::collections::VecDeque::from([body]);
    while let Some(stmts) = queue.pop_front() {
        for stmt in stmts {
            match stmt {
                Stmt::FunctionDef {
                    name,
                    decorators,
                    parameters,
                    body,
                    ..
                } => {
                    if decorators.iter().any(is_export) {
                        let args = parameters
                            .iter()
                            .filter(|p| p.kind == SyntaxParameterKind::PositionalOrKeyword)
                            .map(|p| {
                                let kind = p.annotation.as_ref().and_then(|a| annotation(a, 0));
                                argument(&p.name, kind.as_deref())
                            });
                        output.method(name, args);
                    }
                    queue.push_back(body);
                }
                Stmt::If { body, orelse, .. }
                | Stmt::While { body, orelse, .. }
                | Stmt::For { body, orelse, .. } => {
                    queue.push_back(body);
                    queue.push_back(orelse);
                }
                _ => {}
            }
        }
    }
}

fn annotation(expr: &Expr, depth: u8) -> Option<String> {
    if depth > 16 {
        return None;
    }
    render(expr, depth).filter(|s| s.chars().count() <= 128)
}

fn render(expr: &Expr, depth: u8) -> Option<String> {
    let child = |item| annotation(item, depth + 1);
    Some(match expr {
        Expr::Name { id, .. } => id.clone(),
        Expr::Attribute { value, attr, .. } => format!("{}.{attr}", child(value)?),
        Expr::Subscript { value, slice, .. } => format!("{}[{}]", child(value)?, child(slice)?),
        Expr::Tuple { elements, .. } => elements
            .iter()
            .map(child)
            .collect::<Option<Vec<_>>>()?
            .join(", "),
        Expr::Constant {
            value: Constant::None,
            ..
        } => "None".into(),
        Expr::Constant {
            value: Constant::Str(s),
            ..
        } => quoted(s),
        _ => return None,
    })
}

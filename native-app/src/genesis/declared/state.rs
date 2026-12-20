use super::*;

// The VM's desired set has already validated key bindings and total power.
// ML genesis additionally forbids power fallback, duplicate members and
// (in strict mode) missing custody of validators or reward destinations.
pub(super) fn validate(
    block: &Value,
    validators: &[ValidatorUpdate],
    name: &str,
    view: &StateView,
) -> Result<()> {
    if let Some(rewards) = block["rewards"].as_array() {
        for entry in rewards {
            ensure!(
                !entry["key"]
                    .as_str()
                    .context("missing reward key")?
                    .starts_with("validators."),
                "genesis rewards cannot override validator state"
            );
        }
    }
    let strict = admission::strict(view)?;
    ensure!(
        !strict || name == ML,
        "strict genesis requires ML-DSA-65 validators"
    );
    let members = if name == ML {
        ml_members(block, view, validators, strict)?
    } else {
        validators
            .iter()
            .map(|update| {
                let Sum::Ed25519(raw) = key(update)? else {
                    bail!("mixed genesis validator suites")
                };
                Ok(hex::encode(raw))
            })
            .collect::<Result<_>>()?
    };
    baseline(view, &members, validators)
}

fn ml_members(
    block: &Value,
    view: &StateView,
    validators: &[ValidatorUpdate],
    strict: bool,
) -> Result<Vec<String>> {
    let V::List(active) = get(view, "validators.active_validators")? else {
        bail!("missing validator members")
    };
    ensure!(
        active.len() == validators.len(),
        "duplicate ML-DSA genesis validator"
    );
    // Explicit null deletes the staged key. Only an absent declaration
    // permits the default power, so inspect the original last writes.
    let powers: HashMap<_, _> = block["genesis"]
        .as_array()
        .context("missing state")?
        .iter()
        .filter_map(|row| {
            Some((
                row["key"].as_str()?.strip_prefix("validators.powers:")?,
                &row["value"],
            ))
        })
        .collect();
    let mut members = Vec::new();
    for (name, update) in active.into_iter().zip(validators) {
        let V::String(member) = name else {
            bail!("invalid validator member")
        };
        if let Some(power) = powers.get(member.as_str()) {
            ensure!(
                decoded(power)? == V::Int(update.power.into()),
                "invalid ML-DSA genesis validator power"
            );
        }
        if strict {
            custody(view, &member)?;
        }
        members.push(member);
    }
    Ok(members)
}

fn custody(view: &StateView, member: &str) -> Result<()> {
    let reward = get(view, &format!("validators.reward_keys:{member}"))?;
    let recipient = match &reward {
        value if !is_truthy(value) => member,
        V::String(s) => s,
        _ => bail!("invalid validator reward key"),
    };
    for key in [member, recipient] {
        ensure!(
            view.contains(&record_key(key))
                .map_err(anyhow::Error::msg)?,
            "missing strict genesis validator custody"
        );
    }
    Ok(())
}

fn baseline(view: &StateView, members: &[String], validators: &[ValidatorUpdate]) -> Result<()> {
    let baseline = match get(view, "validators.__consensus__")? {
        V::None => return Ok(()),
        V::Dict(entries) => entries,
        _ => bail!("invalid validator baseline"),
    };
    ensure!(
        baseline.len() == members.len(),
        "wrong validator baseline size"
    );
    for (member, validator) in members.iter().zip(validators) {
        ensure!(
            baseline.contains(&(V::String(member.clone()), V::Int(validator.power.into()))),
            "wrong genesis validator baseline"
        );
    }
    Ok(())
}

//! The key of a [`crate::Value::Object`] — a Python dict key, with its type
//! kept (#2339).
//!
//! # Why this type exists
//!
//! `Value::Object` was an `IndexMap<String, Value>`, so every key was a Rust
//! `String`. Two symptoms followed, and #2339 argued they pulled in opposite
//! directions and so needed a design decision rather than a patch:
//!
//! 1. `{% if 0 in d %}` matched a `"0"` key, because the `in` arm compared
//!    `map.contains_key(&needle.to_string())` — a gate opening on a
//!    coincidence of `Display` formatting.
//! 2. A dict with any non-string key was **not a mapping at all**: PyO3's
//!    extraction required string keys, so `{0: 1}` fell through to its `repr`
//!    and `{% for k in d %}` iterated that string one character at a time.
//!
//! The reason the obvious fix for (1) was written, measured and **reverted**
//! in PR #2341 was a premise about the wire format: that djust coerces every
//! dict key to a string, so the `to_string()` was the only thing keeping
//! `{% if pk in d %}` resolving against a view's own `{pk: …}` mapping.
//!
//! **That premise is false**, and measuring it is what unblocked this. The
//! render path has no JSON hop — `LiveView.render()` hands the live Python
//! dict to PyO3 directly — so an int-keyed dict was never string-keyed by the
//! time it got here; it was not a mapping at all, and `{% if pk in d %}`
//! answered `MISS` on it already. The coercion protected nothing; its only
//! effect was to make djust wrong for the string-keyed case. Once the key
//! carries its type both symptoms are the same one fix, and both answers
//! become Python's simultaneously.
//!
//! # Numeric keys are conflated, because Python conflates them
//!
//! `hash(1) == hash(1.0) == hash(True)` and `1 == 1.0 == True`, so
//! `{1: "a"}[True]` and `{1: "a"}[1.0]` both resolve in CPython. A key type
//! that compared by VARIANT would answer False there — a new divergence
//! bought by the fix, which is precisely the "a partial model is a new
//! divergence, not a fix" failure shape. So [`ObjectKey`] hashes and compares
//! numerics **by value** across `Int` / `Float` / `Bool` / `Decimal` /
//! `BigInt`, while keeping the variant for DISPLAY: `repr({True: 1})` is
//! `{True: 1}`, not `{1: 1}`.
//!
//! # `Hash` is hand-written so `map.get("name")` still works
//!
//! Every internal producer (the model serializer, context frames, VDOM props)
//! builds string-keyed maps and looks them up with a `&str` literal — 232
//! such lines at the time of writing. Rather than rewrite them, `Str` hashes
//! **exactly as its `str` does**, with no discriminant, and [`Equivalent`] is
//! implemented for `str` / `String`. `IndexMap::get("x")` therefore lands in
//! the same bucket and compares equal, unchanged. Non-string variants hash
//! under a discriminant tag, so they can never collide with a string.
//!
//! # The wire is still lossy, and says so
//!
//! [`ObjectKey`] serializes as its string form in **both** JSON and msgpack,
//! and deserializes back as [`ObjectKey::Str`]. That is not a shortcut:
//!
//! * JSON has no other kind of key. CPython's own `json.dumps({0: 1})` is
//!   `'{"0": 1}'`, so a stringifying encoder is the *faithful* one.
//! * msgpack **could** carry a typed key, and deliberately does not. Making
//!   it would mean the same view renders differently depending on which
//!   transport carried it — a parallel-path drift (CLAUDE.md #1646) bought
//!   for a shape no template can observe, since the render path never
//!   serializes at all.
//!
//! So a round trip through either encoding turns `{0: 1}` into `{"0": 1}`,
//! exactly as CPython's does. Pinned in
//! `python/tests/test_dict_keys_keep_their_type_2339.py::TestTheWireStillStringifies`
//! rather than left as a silent property.

use std::borrow::Cow;
use std::hash::{Hash, Hasher};

use serde::{Serialize, Serializer};

/// A discriminant byte mixed into the hash of every NON-string variant.
///
/// `Str` deliberately writes no tag at all — that is what makes its hash
/// identical to the underlying `str`'s and keeps `map.get("literal")`
/// working. Every other variant must therefore write something, or an
/// `Int(0)` could land in `"0"`'s bucket and the `Equivalent` comparison
/// would be the only thing standing between them.
const NON_STR_TAG: u8 = 0xE1;

/// The tag written for any key that compares numerically, so `Int(1)`,
/// `Float(1.0)`, `Bool(true)` and `Decimal("1")` share one bucket.
const NUM_TAG: u8 = 0xE2;

/// A Python dict key.
///
/// The variants mirror [`crate::Value`]'s scalar shapes, plus `Tuple` (a
/// Python tuple is hashable and so may be a key) and `Other`, which carries
/// an arbitrary hashable object's `repr()` so that a dict keyed by, say, a
/// model instance is still a MAPPING rather than collapsing to its own repr.
#[derive(Debug, Clone)]
pub enum ObjectKey {
    Str(String),
    /// A `str` key whose value is a CALLED method's result (#4267): a path-JIT row of a
    /// template that sorts by a method (`dictsort:'get_username'`) and also prints it
    /// (`{{ u.get_username }}`). Django's `dictsort` never calls a method key, so it orders
    /// bound methods and renders `""`; this key tells the engine's `dictsort` the same thing
    /// (`value_into_sort_row_pyobject`). Everywhere else it IS a `Str`: it hashes, compares,
    /// orders, prints and serializes as one. From Python it is a
    /// `djust.serialization.CalledName` key, a `str` subclass only the JIT builds.
    Method(String),
    Int(i64),
    Bool(bool),
    None,
    Float(f64),
    /// A Python `Decimal` key, as its exact digit string (mirrors
    /// [`crate::Value::Decimal`]).
    Decimal(String),
    /// A Python `int` too large for `i64`, as its exact digits (mirrors
    /// [`crate::Value::BigInt`]).
    BigInt(String),
    Tuple(Vec<ObjectKey>),
    /// Any other hashable key — a model instance, a `frozenset`, an enum
    /// member — so that such a dict is still a MAPPING rather than collapsing
    /// to its own repr.
    ///
    /// Carries BOTH text forms because a template can reach both and they differ:
    /// `{% for k in d %}{{ k }}{% endfor %}` emits `str(key)` while `{{ d }}`
    /// shows `repr(key)`. Distinct from `Str` so `{'x': 1}` and an object
    /// whose `repr()` is `x` cannot collide, and so [`ObjectKey::py_repr`]
    /// does not add quotes a Python repr never had.
    ///
    /// Boxed (#4319): the two strings would make every key, and so every
    /// entry of every dict a view holds, 48 bytes rather than 32, for a
    /// variant a plain-data dict never has.
    Other(Box<OtherKey>),
}

/// What an [`ObjectKey::Other`] carries.
#[derive(Debug, Clone)]
pub struct OtherKey {
    /// `str(key)`.
    pub display: String,
    /// `repr(key)`.
    pub repr: String,
    /// `hash(key)`. Two keys of one dict can print alike (two customers named
    /// "Bob"); Python tells them apart by this and by `==`.
    pub hash: isize,
    /// The key as a value of the engine: what `{% for k in d %}` binds, so that
    /// `{{ k.name }}` reads the object. Converted like any other value, so a
    /// model is its floored handle.
    pub value: crate::Value,
}

/// The canonical numeric value of a key, when it has one.
///
/// Integers stay exact: ids above 2**53 that differ by one are one `f64`, and
/// as an `f64` they overwrote each other in a dict.
#[derive(Debug, Clone, PartialEq)]
enum Numeric {
    Integer(i128),
    /// An integer beyond `i128`, by its digits.
    BigInteger(String),
    Real(f64),
}

impl Numeric {
    fn from_f64(f: f64) -> Self {
        // An integral f64 in this range converts exactly.
        if f.fract() == 0.0 && f.abs() < 1e38 {
            Numeric::Integer(f as i128)
        } else {
            Numeric::Real(f)
        }
    }

    fn as_f64(&self) -> f64 {
        match self {
            Numeric::Integer(n) => *n as f64,
            Numeric::BigInteger(digits) => digits.parse().unwrap_or(f64::NAN),
            Numeric::Real(f) => *f,
        }
    }

    fn total_cmp(&self, other: &Self) -> std::cmp::Ordering {
        match (self, other) {
            (Numeric::Integer(a), Numeric::Integer(b)) => a.cmp(b),
            _ => self.as_f64().total_cmp(&other.as_f64()),
        }
    }
}

/// `None` for `Str` / `Tuple` / `Other` / `NoneKey`, which never compare
/// numerically, and for a Decimal that does not parse: it is compared
/// structurally instead of silently collapsing to 0.0.
fn numeric(key: &ObjectKey) -> Option<Numeric> {
    match key {
        ObjectKey::Int(n) => Some(Numeric::Integer(i128::from(*n))),
        ObjectKey::Bool(b) => Some(Numeric::Integer(i128::from(*b))),
        ObjectKey::Float(f) => Some(Numeric::from_f64(*f)),
        ObjectKey::BigInt(d) => match d.parse::<i128>() {
            Ok(n) => Some(Numeric::Integer(n)),
            Err(_) => d
                .parse::<f64>()
                .ok()
                .map(|_| Numeric::BigInteger(d.clone())),
        },
        ObjectKey::Decimal(d) => {
            let whole = match d.split_once('.') {
                Some((whole, fraction)) if fraction.bytes().all(|b| b == b'0') => whole,
                _ => d.as_str(),
            };
            match whole.parse::<i128>() {
                Ok(n) => Some(Numeric::Integer(n)),
                Err(_) => d.parse::<f64>().ok().map(Numeric::from_f64),
            }
        }
        _ => None,
    }
}

impl ObjectKey {
    /// The key as a `str`, when it is one.
    ///
    /// Used by the places that genuinely need a string key — JSON
    /// serialization, and the `__str__` / tag lookups.
    pub fn as_str(&self) -> Option<&str> {
        match self {
            ObjectKey::Str(s) | ObjectKey::Method(s) => Some(s.as_str()),
            _ => None,
        }
    }

    /// The key rendered the way `str()` renders it — what `{% for k in d %}`
    /// emits into the template.
    pub fn to_display_string(&self) -> Cow<'_, str> {
        match self {
            ObjectKey::Str(s) | ObjectKey::Method(s) => Cow::Borrowed(s.as_str()),
            ObjectKey::Other(other) => Cow::Borrowed(other.display.as_str()),
            _ => Cow::Owned(crate::Value::from(self.clone()).to_string()),
        }
    }

    /// The key rendered the way `repr()` renders it — what `{{ d }}` shows
    /// INSIDE the braces.
    pub fn py_repr(&self) -> String {
        match self {
            // NOT quoted: `Other` already holds a `repr()`.
            ObjectKey::Other(other) => other.repr.clone(),
            other => crate::Value::from(other.clone()).py_repr(),
        }
    }
}

/// A key back to a [`crate::Value`] — what `{% for k in d %}` binds, and what
/// `.items` / `.keys` yield.
impl From<ObjectKey> for crate::Value {
    fn from(key: ObjectKey) -> Self {
        match key {
            ObjectKey::Str(s) | ObjectKey::Method(s) => crate::Value::String(s),
            ObjectKey::Int(n) => crate::Value::Integer(n),
            ObjectKey::Bool(b) => crate::Value::Bool(b),
            ObjectKey::None => crate::Value::None,
            ObjectKey::Float(f) => crate::Value::Float(f),
            ObjectKey::Decimal(d) => crate::Value::Decimal(d),
            ObjectKey::BigInt(d) => crate::Value::BigInt(d),
            ObjectKey::Tuple(items) => {
                crate::Value::Tuple(items.into_iter().map(crate::Value::from).collect())
            }
            ObjectKey::Other(other) => other.value,
        }
    }
}

/// A [`crate::Value`] used as a lookup NEEDLE — `{% if x in d %}`.
///
/// Returns `None` for a value Python could not hash either (a list, a dict),
/// which is the honest answer: `[] in {}` raises `TypeError` there, and the
/// caller renders the `{% else %}` branch rather than matching something.
impl ObjectKey {
    pub fn from_value(value: &crate::Value) -> Option<ObjectKey> {
        Some(match value {
            crate::Value::String(s) | crate::Value::SafeString(s) | crate::Value::ModelName(s) => {
                ObjectKey::Str(s.clone())
            }
            crate::Value::Integer(n) => ObjectKey::Int(*n),
            crate::Value::Bool(b) => ObjectKey::Bool(*b),
            crate::Value::None => ObjectKey::None,
            crate::Value::Float(f) => ObjectKey::Float(*f),
            crate::Value::Decimal(d) => ObjectKey::Decimal(d.clone()),
            crate::Value::BigInt(d) => ObjectKey::BigInt(d.clone()),
            // The DISPLAY string, which is exactly the `ObjectKey::Str` this
            // needle was before `Value::Encoded` existed (#2448) — a datetime
            // used to reach here as `Value::String(str(o))`. A real datetime
            // KEY lands on `ObjectKey::Other` via `py_object_key`, so
            // `{% if dt in d %}` missed then and misses now; carrying the
            // display keeps a match against a genuine `str()` key working, and
            // changing either side is #2429's typed-key question, not this one.
            crate::Value::Encoded(e) => ObjectKey::Str(e.display().to_string()),
            crate::Value::Tuple(items) | crate::Value::NamedTuple { items, .. } => {
                ObjectKey::Tuple(
                    items
                        .iter()
                        .map(ObjectKey::from_value)
                        .collect::<Option<_>>()?,
                )
            }
            // `Missing` is an ABSENT key, not a value: an unresolved variable
            // must miss the lookup, never match a key that happens to hold
            // the empty string.
            // A view is unhashable in Python too, so `d.keys() in other` raises
            // there and misses here (#2340).
            crate::Value::Missing
            | crate::Value::List(_)
            | crate::Value::Object(_)
            | crate::Value::DictView { .. } => return None,
        })
    }
}

/// What iterating a Python `dict` yields: its KEYS, each as the value it is.
///
/// **The one definition of that rule.** It had three copies within a day of
/// the key type landing — `Node::For`'s normalisation, `iter_values` (which
/// feeds `|length` / `|join` / `|unordered_list`) and `Context::dict_view`'s
/// `keys` arm — which is the parallel-path-drift shape (CLAUDE.md #1646) at
/// its very beginning. Converged before it could drift.
///
/// The distinction the `Value::from` makes is real but only observable
/// through a COMPARISON: `{% for k in d %}{{ k }}{% endfor %}` renders `0`
/// either way, and it is `{% if k == 0 %}` that tells an `Integer` key from
/// the text `"0"`. Measured — every `iter_values` consumer merely counts or
/// stringifies, so the gate-off mutation survived there until this
/// convergence gave all three sites one mechanism and one test to kill it.
pub fn dict_iteration_values(
    map: &indexmap::IndexMap<ObjectKey, crate::Value>,
) -> Vec<crate::Value> {
    map.keys().cloned().map(crate::Value::from).collect()
}

impl From<&str> for ObjectKey {
    fn from(s: &str) -> Self {
        ObjectKey::Str(s.to_string())
    }
}

impl From<String> for ObjectKey {
    fn from(s: String) -> Self {
        ObjectKey::Str(s)
    }
}

impl From<&String> for ObjectKey {
    fn from(s: &String) -> Self {
        ObjectKey::Str(s.clone())
    }
}

impl std::fmt::Display for ObjectKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.to_display_string())
    }
}

impl PartialEq for ObjectKey {
    fn eq(&self, other: &Self) -> bool {
        // Numeric-first, so `Int(1) == Float(1.0) == Bool(true)` the way
        // Python's dict lookup does. Both sides must be numeric; a `Str` is
        // never equal to a number even when it looks like one, which is
        // symptom 1 of #2339.
        match (numeric(self), numeric(other)) {
            (Some(a), Some(b)) => a == b,
            (Some(_), None) | (None, Some(_)) => false,
            (None, None) => match (self, other) {
                (
                    ObjectKey::Str(a) | ObjectKey::Method(a),
                    ObjectKey::Str(b) | ObjectKey::Method(b),
                ) => a == b,
                (ObjectKey::None, ObjectKey::None) => true,
                // Without asking Python, as this runs with no GIL held.
                (ObjectKey::Other(a), ObjectKey::Other(b)) => a.hash == b.hash && a.repr == b.repr,
                (ObjectKey::Tuple(a), ObjectKey::Tuple(b)) => a == b,
                // A Decimal/BigInt whose digits do not parse falls here.
                (ObjectKey::Decimal(a), ObjectKey::Decimal(b)) => a == b,
                (ObjectKey::BigInt(a), ObjectKey::BigInt(b)) => a == b,
                _ => false,
            },
        }
    }
}

impl Eq for ObjectKey {}

impl ObjectKey {
    /// `str(type(key))` — CPython's tie-break for two keys that cannot be
    /// ordered against each other.
    fn type_name(&self) -> &'static str {
        match self {
            ObjectKey::Str(_) | ObjectKey::Method(_) => "<class 'str'>",
            ObjectKey::Int(_) | ObjectKey::BigInt(_) => "<class 'int'>",
            ObjectKey::Bool(_) => "<class 'bool'>",
            ObjectKey::None => "<class 'NoneType'>",
            ObjectKey::Float(_) => "<class 'float'>",
            ObjectKey::Decimal(_) => "<class 'decimal.Decimal'>",
            ObjectKey::Tuple(_) => "<class 'tuple'>",
            ObjectKey::Other(_) => "<class 'object'>",
        }
    }
}

/// Ordering for the one caller that needs it: `pprint`, which sorts a dict's
/// keys.
///
/// Mirrors CPython's `pprint._safe_key`, measured rather than assumed:
///
/// * Mutually orderable keys compare by VALUE. Every numeric kind is mutually
///   orderable in Python (`Decimal(1) < 2.0 < True` all work), so they form
///   one group — `pformat({True: 1, 0: 2, 1.5: 3})` is `{0: 2, True: 1, 1.5: 3}`.
/// * Otherwise CPython falls back to `(str(type(obj)), id(obj))`. The
///   type-name half is reproduced; the `id()` half deliberately is NOT,
///   because it is a memory address — CPython's own output is not
///   reproducible across runs there, so matching it is impossible and
///   copying it would only make djust nondeterministic too. Equal type names
///   fall back to the key's `repr`, which is stable.
impl Ord for ObjectKey {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        if let (Some(a), Some(b)) = (numeric(self), numeric(other)) {
            return a.total_cmp(&b);
        }
        match (self, other) {
            (
                ObjectKey::Str(a) | ObjectKey::Method(a),
                ObjectKey::Str(b) | ObjectKey::Method(b),
            ) => a.cmp(b),
            (ObjectKey::Tuple(a), ObjectKey::Tuple(b)) => a.cmp(b),
            (ObjectKey::None, ObjectKey::None) => std::cmp::Ordering::Equal,
            _ => self
                .type_name()
                .cmp(other.type_name())
                .then_with(|| self.py_repr().cmp(&other.py_repr())),
        }
    }
}

impl PartialOrd for ObjectKey {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

impl Hash for ObjectKey {
    fn hash<H: Hasher>(&self, state: &mut H) {
        // Every numeric key hashes under one tag and one canonical form, so
        // the `Int(1) == Float(1.0)` equality above cannot put two equal keys
        // in different buckets — the bug that makes a HashMap silently lose
        // entries.
        if let Some(n) = numeric(self) {
            state.write_u8(NUM_TAG);
            match n {
                Numeric::Integer(n) => {
                    state.write_u8(0);
                    n.hash(state);
                }
                Numeric::BigInteger(digits) => {
                    state.write_u8(1);
                    digits.hash(state);
                }
                Numeric::Real(f) => {
                    state.write_u8(2);
                    f.to_bits().hash(state);
                }
            }
            return;
        }
        match self {
            // NO tag — this is what makes `map.get("x")` find the bucket that
            // `ObjectKey::Str("x")` was inserted into. See the module docs.
            ObjectKey::Str(s) | ObjectKey::Method(s) => s.hash(state),
            ObjectKey::None => {
                state.write_u8(NON_STR_TAG);
                state.write_u8(2);
            }
            ObjectKey::Other(other) => {
                state.write_u8(NON_STR_TAG);
                state.write_u8(3);
                other.hash.hash(state);
            }
            ObjectKey::Tuple(items) => {
                state.write_u8(NON_STR_TAG);
                state.write_u8(4);
                items.hash(state);
            }
            ObjectKey::Decimal(d) => {
                state.write_u8(NON_STR_TAG);
                state.write_u8(5);
                d.hash(state);
            }
            ObjectKey::BigInt(d) => {
                state.write_u8(NON_STR_TAG);
                state.write_u8(6);
                d.hash(state);
            }
            // Unreachable: every remaining variant is numeric and returned
            // above. Written out rather than `unreachable!()` so a future
            // variant cannot panic in a renderer.
            ObjectKey::Int(_) | ObjectKey::Bool(_) | ObjectKey::Float(_) => {
                state.write_u8(NON_STR_TAG);
                state.write_u8(7);
            }
        }
    }
}

// `IndexMap::get(&Q)` needs `Q: Hash + Equivalent<K>`. With the `Hash` impl
// above matching `str`'s for the `Str` variant, these two make every existing
// `map.get("literal")` / `map.contains_key("literal")` call site compile and
// behave exactly as it did.
impl indexmap::Equivalent<ObjectKey> for str {
    fn equivalent(&self, key: &ObjectKey) -> bool {
        matches!(key, ObjectKey::Str(s) | ObjectKey::Method(s) if s.as_str() == self)
    }
}

impl indexmap::Equivalent<ObjectKey> for String {
    fn equivalent(&self, key: &ObjectKey) -> bool {
        matches!(key, ObjectKey::Str(s) | ObjectKey::Method(s) if s == self)
    }
}

/// Serializes as the key's STRING form, in every format.
///
/// See the module docs: JSON cannot express another kind of key, and msgpack
/// deliberately matches it rather than letting the transport decide what a
/// template renders.
impl Serialize for ObjectKey {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&self.to_display_string())
    }
}

impl<'de> serde::Deserialize<'de> for ObjectKey {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        // A string, because that is the only thing the serializer above ever
        // writes. Accepting more here would make the codec asymmetric.
        String::deserialize(deserializer).map(ObjectKey::Str)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use indexmap::IndexMap;

    /// An object key that prints as `text`.
    fn other(text: &str, hash: isize) -> ObjectKey {
        ObjectKey::Other(Box::new(OtherKey {
            display: text.into(),
            repr: text.into(),
            hash,
            value: crate::Value::String(text.into()),
        }))
    }

    /// Two customers named "Bob" are two entries of a dict.
    #[test]
    fn two_objects_that_print_alike_are_two_keys() {
        assert_eq!(other("Bob", 1), other("Bob", 1));
        assert_ne!(other("Bob", 1), other("Bob", 2));
    }

    #[test]
    fn a_str_key_hashes_exactly_as_its_str_does() {
        // The property the whole "232 call sites keep compiling" argument
        // rests on. Asserted rather than assumed: if it broke, every
        // `map.get("literal")` would silently miss.
        use std::collections::hash_map::DefaultHasher;
        let h = |x: &dyn Fn(&mut DefaultHasher)| {
            let mut s = DefaultHasher::new();
            x(&mut s);
            s.finish()
        };
        for s in ["", "a", "items", "__str__", "0"] {
            let as_key = h(&|st| ObjectKey::Str(s.to_string()).hash(st));
            let as_str = h(&|st| s.hash(st));
            assert_eq!(as_key, as_str, "{s:?}");
        }
    }

    #[test]
    fn a_string_literal_lookup_still_finds_a_str_key() {
        let mut m: IndexMap<ObjectKey, u8> = IndexMap::new();
        m.insert(ObjectKey::Str("name".into()), 1);
        assert_eq!(m.get("name"), Some(&1));
        assert!(m.contains_key("name"));
        assert_eq!(m.get("other"), None);
    }

    #[test]
    fn an_int_key_is_not_the_string_that_prints_the_same() {
        // Symptom 1 of #2339, at the type level.
        let mut m: IndexMap<ObjectKey, u8> = IndexMap::new();
        m.insert(ObjectKey::Str("0".into()), 1);
        assert_eq!(m.get(&ObjectKey::Int(0)), None);
        assert_eq!(m.get(&ObjectKey::Str("0".into())), Some(&1));
    }

    #[test]
    fn numeric_keys_conflate_the_way_python_conflates_them() {
        let mut m: IndexMap<ObjectKey, u8> = IndexMap::new();
        m.insert(ObjectKey::Int(1), 7);
        for probe in [
            ObjectKey::Int(1),
            ObjectKey::Float(1.0),
            ObjectKey::Bool(true),
            ObjectKey::Decimal("1".into()),
        ] {
            assert_eq!(m.get(&probe), Some(&7), "{probe:?}");
        }
        assert_eq!(m.get(&ObjectKey::Float(1.5)), None);
        assert_eq!(m.get(&ObjectKey::Str("1".into())), None);
    }

    #[test]
    fn neighbouring_ids_above_two_to_the_53_are_separate_keys() {
        let mut m: IndexMap<ObjectKey, u8> = IndexMap::new();
        for (value, id) in (0u8..).zip(1_234_567_890_123_456_789_i64..=1_234_567_890_123_456_791) {
            m.insert(ObjectKey::Int(id), value);
        }
        assert_eq!(m.len(), 3);
        assert_eq!(m.get(&ObjectKey::Int(1_234_567_890_123_456_792)), None);
        assert_eq!(
            m.get(&ObjectKey::BigInt("1234567890123456790".into())),
            Some(&1)
        );
        assert_eq!(
            m.get(&ObjectKey::Decimal("1234567890123456791.00".into())),
            Some(&2)
        );
        let big = |digits: &str| ObjectKey::BigInt(digits.repeat(30));
        assert_ne!(big("12"), big("13"));
        assert_eq!(big("12"), big("12"));
    }

    #[test]
    fn equal_keys_hash_equal() {
        // The invariant a hand-written Hash can break silently: two keys that
        // compare equal but hash differently make the map lose entries.
        use std::collections::hash_map::DefaultHasher;
        let hash = |k: &ObjectKey| {
            let mut s = DefaultHasher::new();
            k.hash(&mut s);
            s.finish()
        };
        let keys = [
            ObjectKey::Str("1".into()),
            ObjectKey::Int(1),
            ObjectKey::Float(1.0),
            ObjectKey::Bool(true),
            ObjectKey::Bool(false),
            ObjectKey::Int(0),
            ObjectKey::None,
            ObjectKey::Decimal("1".into()),
            ObjectKey::BigInt("1".into()),
            other("obj", 7),
            ObjectKey::Tuple(vec![ObjectKey::Int(1)]),
            ObjectKey::Float(1.5),
            ObjectKey::Decimal("1.50".into()),
            ObjectKey::Decimal("1E+3".into()),
            ObjectKey::Int(1000),
            ObjectKey::Float(-0.0),
        ];
        for a in &keys {
            for b in &keys {
                if a == b {
                    assert_eq!(hash(a), hash(b), "{a:?} == {b:?} but hashes differ");
                }
            }
        }
    }

    #[test]
    fn none_and_false_and_zero_are_pythons_three_answers() {
        // `None` is not falsy-numeric: `{None: 1}[0]` raises in Python.
        assert_ne!(ObjectKey::None, ObjectKey::Int(0));
        assert_ne!(ObjectKey::None, ObjectKey::Bool(false));
        // But `False == 0` there, and here.
        assert_eq!(ObjectKey::Bool(false), ObjectKey::Int(0));
    }

    #[test]
    fn other_is_not_a_str_that_reads_the_same() {
        assert_ne!(other("x", 7), ObjectKey::Str("x".into()));
    }

    /// #4267: a called method's key is a `Str` to everything but `dictsort`: one bucket, equal,
    /// the same text, the same order, the same wire spelling.
    #[test]
    fn a_method_key_is_a_str_everywhere() {
        let method = ObjectKey::Method("get_username".into());
        let column = ObjectKey::Str("get_username".into());
        assert_eq!(method, column);
        assert_eq!(method.cmp(&column), std::cmp::Ordering::Equal);
        assert_eq!(method.as_str(), Some("get_username"));
        assert_eq!(method.to_display_string(), "get_username");
        assert_eq!(method.py_repr(), column.py_repr());
        assert_eq!(method.type_name(), "<class 'str'>");
        assert_eq!(
            serde_json::to_string(&method).unwrap(),
            serde_json::to_string(&column).unwrap()
        );
        let mut m: IndexMap<ObjectKey, i32> = IndexMap::new();
        m.insert(method.clone(), 1);
        assert_eq!(m.get("get_username"), Some(&1));
        assert_eq!(m.get(&column), Some(&1));
        assert_eq!(m.get(&"get_username".to_string()), Some(&1));
        assert!(matches!(
            crate::Value::from(method),
            crate::Value::String(s) if s == "get_username"
        ));
    }
}

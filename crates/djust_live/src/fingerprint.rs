//! Native content digest of Python data structures for change detection (#4325, #4528).
//!
//! `djust.change_detection` decides "did this value change?" by computing a
//! 128-bit structural digest of LiveView state without keeping references to
//! mutable containers.
//!
//! Two Rust entry points share one prefix-free encoding and one keyed
//! streaming `TeeHasher` (two per-process SipHash keys, 128-bit output, no
//! intermediate `Vec<u8>` buffer copies and no intermediate Python tuple
//! trees):
//!
//! * [`plain_digest`] (#4325): accepts ONLY exact `dict` / `list` / `tuple`
//!   nodes and exact `str` / `int` / `float` / `bool` / `bytes` / `None`
//!   leaves within `MAX_DEPTH` and `budget`. Returns `None` for anything else.
//! * [`structural_digest`] (#4528): walks ALL structural Python containers
//!   (`dict`, `list`, `tuple`, `set`, `frozenset`, container subclasses, and
//!   `STATE_MARKER` objects such as `BoundComponent`) and ALL standard value
//!   leaves (`Decimal`, `date`, `datetime`, `time`, `timedelta`, `UUID`,
//!   scalar subclasses like `SafeString`/`IntEnum`, cycles, depth caps, and
//!   opaque objects via an identity-serial callback). Returns
//!   `(digest, nodes_used, is_plain, row_digests)`, or `None` ONLY when the
//!   node budget is exhausted (so Python's truncation warning runs unchanged).
//!
//! Because both entry points share the exact same encoding and domain tag
//! (`DOMAIN = 0xD1`), any plain-data value produces the **bit-for-bit same**
//! 16-byte digest and per-row digests through both [`plain_digest`] and
//! [`structural_digest`], as well as incrementally via [`digest_row`] +
//! [`combine_row_digests`] (used by `KeyedList`).
//!
//! ## The encoding
//!
//! Every node feeds a one-byte tag plus a fixed-width or length-prefixed body
//! directly into two SipHash hashers, so the byte stream is prefix-free and
//! two values hash identically exactly when their Python fingerprint trees are
//! equal:
//!
//! | node            | bytes                                                                |
//! |-----------------|----------------------------------------------------------------------|
//! | `None`          | `0`                                                                  |
//! | `bool`          | `b`, 0 or 1 (never `n`: `True == 1` must not hold)                   |
//! | `int`           | `n` + 8 bytes (i64) or `N` + len + hex                               |
//! | `float`         | `f` + IEEE-754 bits (`-0.0` differs from `0.0`)                      |
//! | `str`           | `s` + PEP-393 kind + code-point count + raw code units               |
//! | `bytes`         | `y` + len + data                                                     |
//! | `list`          | `L` + len + items (root list: `R` + len + per-item 16B `r` digests)  |
//! | `tuple`         | `T` + len + items                                                    |
//! | `dict`          | `D` + len + (key, value) pairs                                       |
//! | `set`/`frozen`  | `S` + len + sorted per-member 16B `m` digests                        |
//! | `Decimal`       | `C` + len + `str(value)`                                             |
//! | `date`          | `d` + year(i32) + month(u8) + day(u8)                                |
//! | `datetime`      | `t` + y/m/d/h/m/s/us/fold + tzflag + optional `repr(tzinfo)`         |
//! | `time`          | `m` + h/m/s/us/fold + tzflag + optional `repr(tzinfo)`               |
//! | `timedelta`     | `w` + days(i32) + seconds(i32) + microseconds(i32)                   |
//! | `UUID`          | `u` + 16 raw big-endian bytes                                        |
//! | scalar subclass | `K` + type qualname + base scalar encoding                           |
//! | identity serial | `O` + serial(u64)                                                    |
//! | identity addr   | `I` + ptr(u64) (cycles, depth cap, non-weakref opaque objects)       |

use once_cell::sync::Lazy;
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyDate, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess, PyDict,
    PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTime, PyTimeAccess, PyTuple, PyType,
    PyTzInfoAccess,
};
use std::collections::hash_map::RandomState;
use std::hash::{BuildHasher, Hasher};
use std::sync::atomic::{AtomicU8, Ordering};

/// `change_detection._MAX_DEPTH`: a container this deep is not walked.
pub const MAX_DEPTH: usize = 32;

/// Hashed before anything else (version 1 of the native encoding).
const DOMAIN: u8 = 0xD1;

static KEYS: Lazy<(RandomState, RandomState)> =
    Lazy::new(|| (RandomState::new(), RandomState::new()));

/// Test-only sabotage for the change-detection oracle: 1 hashes a `bool` as
/// the `int` it equals. Never set outside `test_per_turn_oracle.py`.
static SABOTAGE: AtomicU8 = AtomicU8::new(0);

#[inline]
fn digest_of(bytes: &[u8]) -> [u8; 16] {
    let mut a = KEYS.0.build_hasher();
    let mut b = KEYS.1.build_hasher();
    a.write(bytes);
    b.write(bytes);
    let mut out = [0u8; 16];
    out[..8].copy_from_slice(&a.finish().to_le_bytes());
    out[8..].copy_from_slice(&b.finish().to_le_bytes());
    out
}

/// Reusable contiguous byte buffer hashed once per row/container via two
/// SipHash-1-3 passes over a flat slice (~2x faster than per-byte streaming).
struct TeeHasher {
    buf: Vec<u8>,
}

impl TeeHasher {
    #[inline]
    fn new() -> Self {
        Self {
            buf: Vec::with_capacity(256),
        }
    }

    #[inline]
    fn clear(&mut self) {
        self.buf.clear();
    }

    #[inline]
    fn push(&mut self, byte: u8) {
        self.buf.push(byte);
    }

    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        self.buf.extend_from_slice(bytes);
    }

    #[inline]
    fn write_len(&mut self, n: usize) {
        self.buf.extend_from_slice(&(n as u64).to_le_bytes());
    }

    #[inline]
    fn write_str_tagged(&mut self, s: &str) {
        self.write_len(s.len());
        self.buf.extend_from_slice(s.as_bytes());
    }

    #[inline]
    fn finish_ref(&self) -> [u8; 16] {
        digest_of(&self.buf)
    }

    #[inline]
    fn finish(self) -> [u8; 16] {
        digest_of(&self.buf)
    }
}

/// Cached exact Python type objects for `_VALUE_LEAVES` (`Decimal`, `UUID`,
/// `datetime.*`). Holding `Py<PyType>` keeps the raw `PyTypeObject` pointers
/// valid for the lifetime of the process so exact-type checks are a single
/// pointer comparison.
struct RichTypes {
    _keep_alive: [Py<PyType>; 6],
    decimal_ptr: *mut ffi::PyTypeObject,
    uuid_ptr: *mut ffi::PyTypeObject,
    date_ptr: *mut ffi::PyTypeObject,
    datetime_ptr: *mut ffi::PyTypeObject,
    time_ptr: *mut ffi::PyTypeObject,
    timedelta_ptr: *mut ffi::PyTypeObject,
}

// SAFETY: `Py<PyType>` is `Send + Sync`, and the cached `PyTypeObject`
// pointers are only dereferenced or compared while holding the GIL (`Python`).
unsafe impl Send for RichTypes {}
unsafe impl Sync for RichTypes {}

static RICH_TYPES: PyOnceLock<RichTypes> = PyOnceLock::new();

fn rich_types(py: Python<'_>) -> PyResult<&'static RichTypes> {
    RICH_TYPES.get_or_try_init(py, || {
        let decimal = py
            .import("decimal")?
            .getattr("Decimal")?
            .cast_into::<PyType>()?
            .unbind();
        let uuid = py
            .import("uuid")?
            .getattr("UUID")?
            .cast_into::<PyType>()?
            .unbind();
        let dt = py.import("datetime")?;
        let date = dt.getattr("date")?.cast_into::<PyType>()?.unbind();
        let datetime = dt.getattr("datetime")?.cast_into::<PyType>()?.unbind();
        let time = dt.getattr("time")?.cast_into::<PyType>()?.unbind();
        let timedelta = dt.getattr("timedelta")?.cast_into::<PyType>()?.unbind();
        Ok(RichTypes {
            decimal_ptr: decimal.as_ptr() as *mut ffi::PyTypeObject,
            uuid_ptr: uuid.as_ptr() as *mut ffi::PyTypeObject,
            date_ptr: date.as_ptr() as *mut ffi::PyTypeObject,
            datetime_ptr: datetime.as_ptr() as *mut ffi::PyTypeObject,
            time_ptr: time.as_ptr() as *mut ffi::PyTypeObject,
            timedelta_ptr: timedelta.as_ptr() as *mut ffi::PyTypeObject,
            _keep_alive: [decimal, uuid, date, datetime, time, timedelta],
        })
    })
}

/// One walk's shared state: budget counter, plain-data tracker, cycle stack,
/// and optional identity-serial callback for opaque objects.
struct WalkState<'a, 'py> {
    used: i64,
    budget: i64,
    bool_as_int: bool,
    plain_only: bool,
    is_plain: bool,
    path_ids: [usize; MAX_DEPTH],
    path_len: usize,
    rich: Option<&'static RichTypes>,
    identity_fn: Option<&'a Bound<'py, PyAny>>,
}

impl<'a, 'py> WalkState<'a, 'py> {
    #[inline]
    fn count(&mut self) -> bool {
        self.used += 1;
        self.used <= self.budget
    }

    #[inline]
    fn push_path(&mut self, id: usize) -> bool {
        if self.path_ids[..self.path_len].contains(&id) {
            return false;
        }
        if self.path_len < MAX_DEPTH {
            self.path_ids[self.path_len] = id;
            self.path_len += 1;
        }
        true
    }

    #[inline]
    fn pop_path(&mut self) {
        if self.path_len > 0 {
            self.path_len -= 1;
        }
    }

    #[inline]
    fn ensure_rich(&mut self, py: Python<'py>) -> Option<&'static RichTypes> {
        if self.rich.is_none() {
            self.rich = rich_types(py).ok();
        }
        self.rich
    }

    /// Encode an exact builtin scalar (`None`, `str`, `bool`, `int`, `float`,
    /// `bytes`). Returns `Some(true)` if encoded, `Some(false)` on failure,
    /// `None` if not an exact builtin scalar.
    #[inline]
    fn exact_scalar(&mut self, value: &Bound<'py, PyAny>, h: &mut TeeHasher) -> Option<bool> {
        let py = value.py();
        let ptr = value.as_ptr();
        if value.is_none() {
            h.push(b'0');
            return Some(true);
        }
        if value.is_exact_instance_of::<PyString>() {
            // SAFETY: exact `str` (checked above), alive for this call.
            unsafe {
                let kind = ffi::PyUnicode_KIND(ptr) as usize;
                let n = ffi::PyUnicode_GET_LENGTH(ptr) as usize;
                let data = ffi::PyUnicode_DATA(ptr) as *const u8;
                h.push(b's');
                h.push(kind as u8);
                h.write_len(n);
                h.write(std::slice::from_raw_parts(data, n * kind));
            }
            return Some(true);
        }
        if value.is_exact_instance_of::<PyBool>() {
            let truth = value.is(PyBool::new(py, true));
            if self.bool_as_int {
                h.push(b'n');
                h.write(&(truth as i64).to_le_bytes());
            } else {
                h.push(b'b');
                h.push(truth as u8);
            }
            return Some(true);
        }
        if value.is_exact_instance_of::<PyInt>() {
            return Some(self.write_exact_int(py, ptr, h));
        }
        if value.is_exact_instance_of::<PyFloat>() {
            // SAFETY: exact `float`.
            let x = unsafe { ffi::PyFloat_AS_DOUBLE(ptr) };
            h.push(b'f');
            h.write(&x.to_bits().to_le_bytes());
            return Some(true);
        }
        if value.is_exact_instance_of::<PyBytes>() {
            // SAFETY: exact `bytes`, immutable.
            let data = unsafe { value.cast_unchecked::<PyBytes>() }.as_bytes();
            h.push(b'y');
            h.write_len(data.len());
            h.write(data);
            return Some(true);
        }
        None
    }

    #[inline]
    fn write_exact_int(&self, py: Python<'py>, ptr: *mut ffi::PyObject, h: &mut TeeHasher) -> bool {
        let mut overflow: std::os::raw::c_int = 0;
        // SAFETY: exact `int` (or `int` subclass coerced to exact `int`); runs no Python code.
        let small = unsafe { ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow) };
        if overflow == 0 {
            if small == -1 && PyErr::take(py).is_some() {
                return false;
            }
            h.push(b'n');
            h.write(&small.to_le_bytes());
            return true;
        }
        // SAFETY: `PyNumber_ToBase` returns a new reference or NULL.
        let hex = unsafe { Bound::from_owned_ptr_or_opt(py, ffi::PyNumber_ToBase(ptr, 16)) };
        let Some(hex) = hex else {
            let _ = PyErr::take(py);
            return false;
        };
        let Ok(text) = hex.cast_into::<PyString>() else {
            return false;
        };
        let Ok(text) = text.to_str() else {
            return false;
        };
        h.push(b'N');
        h.write_str_tagged(text);
        true
    }

    /// Hash a non-plain scalar subclass (`SafeString`, `IntEnum`, custom
    /// `str`/`int`/`float`/`bytes` subclass, or proxy like `SimpleLazyObject`).
    fn hash_scalar_subclass(&mut self, value: &Bound<'py, PyAny>, h: &mut TeeHasher) -> bool {
        let py = value.py();
        let ty = value.get_type();
        let module = ty
            .getattr("__module__")
            .ok()
            .and_then(|m| m.extract::<String>().ok())
            .unwrap_or_default();
        let qualname = ty
            .getattr("__qualname__")
            .ok()
            .and_then(|q| q.extract::<String>().ok())
            .unwrap_or_default();

        h.push(b'K');
        h.write_str_tagged(&module);
        h.write_str_tagged(&qualname);

        if value.is_instance_of::<PyString>() {
            // SAFETY: extract exact builtin `str` base without calling overridden `__str__`.
            let ptr = value.as_ptr();
            if unsafe { ffi::PyUnicode_Check(ptr) } != 0 {
                unsafe {
                    let kind = ffi::PyUnicode_KIND(ptr) as usize;
                    let n = ffi::PyUnicode_GET_LENGTH(ptr) as usize;
                    let data = ffi::PyUnicode_DATA(ptr) as *const u8;
                    h.push(b's');
                    h.push(kind as u8);
                    h.write_len(n);
                    h.write(std::slice::from_raw_parts(data, n * kind));
                }
                return true;
            }
            if let Ok(base) = value.str() {
                let bptr = base.as_ptr();
                unsafe {
                    let kind = ffi::PyUnicode_KIND(bptr) as usize;
                    let n = ffi::PyUnicode_GET_LENGTH(bptr) as usize;
                    let data = ffi::PyUnicode_DATA(bptr) as *const u8;
                    h.push(b's');
                    h.push(kind as u8);
                    h.write_len(n);
                    h.write(std::slice::from_raw_parts(data, n * kind));
                }
                return true;
            }
            return false;
        }
        if value.is_instance_of::<PyBytes>() {
            if let Ok(b) = value.cast::<PyBytes>() {
                let data = b.as_bytes();
                h.push(b'y');
                h.write_len(data.len());
                h.write(data);
                return true;
            }
            return false;
        }
        if value.is_instance_of::<PyFloat>() {
            let ptr = value.as_ptr();
            let x = if unsafe { ffi::PyFloat_Check(ptr) } != 0 {
                // SAFETY: confirmed PyFloatObject subclass.
                unsafe { ffi::PyFloat_AS_DOUBLE(ptr) }
            } else if let Ok(v) = value.extract::<f64>() {
                v
            } else {
                return false;
            };
            h.push(b'f');
            h.write(&x.to_bits().to_le_bytes());
            return true;
        }
        if value.is_instance_of::<PyInt>() {
            let ptr = value.as_ptr();
            if unsafe { ffi::PyLong_Check(ptr) } != 0 {
                return self.write_exact_int(py, ptr, h);
            }
            // Proxy passing isinstance(..., int): coerce via PyNumber_Long.
            // SAFETY: returns new ref or NULL.
            let coerced = unsafe { Bound::from_owned_ptr_or_opt(py, ffi::PyNumber_Long(ptr)) };
            if let Some(c) = coerced {
                return self.write_exact_int(py, c.as_ptr(), h);
            }
            let _ = PyErr::take(py);
            return false;
        }
        false
    }

    /// Hash one of `_VALUE_LEAVES` (`Decimal`, `date`, `datetime`, `time`,
    /// `timedelta`, `UUID`). Returns `Some(true)` when handled.
    fn hash_value_leaf(&mut self, value: &Bound<'py, PyAny>, h: &mut TeeHasher) -> Option<bool> {
        let py = value.py();
        let types = self.ensure_rich(py)?;
        let ty_ptr = unsafe { ffi::Py_TYPE(value.as_ptr()) };

        if ty_ptr == types.decimal_ptr {
            // Exact `Decimal`: `str(value)` preserves trailing zeros and NaN/Inf.
            let Ok(text) = value.str() else {
                return Some(false);
            };
            let ptr = text.as_ptr();
            unsafe {
                let kind = ffi::PyUnicode_KIND(ptr) as usize;
                let n = ffi::PyUnicode_GET_LENGTH(ptr) as usize;
                let data = ffi::PyUnicode_DATA(ptr) as *const u8;
                h.push(b'C');
                h.push(kind as u8);
                h.write_len(n);
                h.write(std::slice::from_raw_parts(data, n * kind));
            }
            return Some(true);
        }
        if ty_ptr == types.datetime_ptr {
            let Ok(dt) = value.cast::<PyDateTime>() else {
                return Some(false);
            };
            h.push(b't');
            h.write(&dt.get_year().to_le_bytes());
            h.push(dt.get_month());
            h.push(dt.get_day());
            h.push(dt.get_hour());
            h.push(dt.get_minute());
            h.push(dt.get_second());
            h.write(&dt.get_microsecond().to_le_bytes());
            h.push(dt.get_fold() as u8);
            if let Some(tz) = dt.get_tzinfo() {
                h.push(1);
                let Ok(tz_repr) = tz.repr() else {
                    return Some(false);
                };
                let Ok(tz_str) = tz_repr.to_str() else {
                    return Some(false);
                };
                h.write_str_tagged(tz_str);
            } else {
                h.push(0);
            }
            return Some(true);
        }
        if ty_ptr == types.date_ptr {
            let Ok(d) = value.cast::<PyDate>() else {
                return Some(false);
            };
            h.push(b'd');
            h.write(&d.get_year().to_le_bytes());
            h.push(d.get_month());
            h.push(d.get_day());
            return Some(true);
        }
        if ty_ptr == types.time_ptr {
            let Ok(t) = value.cast::<PyTime>() else {
                return Some(false);
            };
            h.push(b'm');
            h.push(t.get_hour());
            h.push(t.get_minute());
            h.push(t.get_second());
            h.write(&t.get_microsecond().to_le_bytes());
            h.push(t.get_fold() as u8);
            if let Some(tz) = t.get_tzinfo() {
                h.push(1);
                let Ok(tz_repr) = tz.repr() else {
                    return Some(false);
                };
                let Ok(tz_str) = tz_repr.to_str() else {
                    return Some(false);
                };
                h.write_str_tagged(tz_str);
            } else {
                h.push(0);
            }
            return Some(true);
        }
        if ty_ptr == types.timedelta_ptr {
            let Ok(td) = value.cast::<PyDelta>() else {
                return Some(false);
            };
            h.push(b'w');
            h.write(&td.get_days().to_le_bytes());
            h.write(&td.get_seconds().to_le_bytes());
            h.write(&td.get_microseconds().to_le_bytes());
            return Some(true);
        }
        if ty_ptr == types.uuid_ptr {
            let Ok(raw) = value.getattr("bytes") else {
                return Some(false);
            };
            let Ok(b) = raw.cast::<PyBytes>() else {
                return Some(false);
            };
            h.push(b'u');
            h.write(b.as_bytes());
            return Some(true);
        }
        None
    }

    /// Hash an opaque non-container object via `identity_fn` (returning
    /// `("o", serial)` or `("i", addr)`) or pointer identity fallback.
    fn hash_opaque_object(&mut self, value: &Bound<'py, PyAny>, h: &mut TeeHasher) -> bool {
        if let Some(id_fn) = self.identity_fn {
            if let Ok(res) = id_fn.call1((value,)) {
                if let Ok(tup) = res.cast::<PyTuple>() {
                    if tup.len() == 2 {
                        if let (Ok(tag_obj), Ok(num_obj)) = (tup.get_item(0), tup.get_item(1)) {
                            if let (Ok(tag), Ok(num)) =
                                (tag_obj.extract::<String>(), num_obj.extract::<u64>())
                            {
                                h.push(if tag == "o" { b'O' } else { b'I' });
                                h.write(&num.to_le_bytes());
                                return true;
                            }
                        }
                    }
                }
            }
            let _ = PyErr::take(value.py());
        }
        h.push(b'I');
        h.write(&(value.as_ptr() as usize as u64).to_le_bytes());
        true
    }

    /// Hash a leaf value without descending into containers (used for fields
    /// excluded by `FINGERPRINT_FIELDS` on a `STATE_MARKER` object).
    fn hash_leaf_only(&mut self, value: &Bound<'py, PyAny>, h: &mut TeeHasher) -> bool {
        if let Some(ok) = self.exact_scalar(value, h) {
            return ok;
        }
        if value.is_instance_of::<PyString>()
            || value.is_instance_of::<PyInt>()
            || value.is_instance_of::<PyFloat>()
            || value.is_instance_of::<PyBytes>()
        {
            return self.hash_scalar_subclass(value, h);
        }
        if let Some(ok) = self.hash_value_leaf(value, h) {
            return ok;
        }
        self.hash_opaque_object(value, h)
    }

    /// Walk `value` at `depth`. Returns `false` when refused (not plain in
    /// `plain_only` mode, or budget exhausted in either mode).
    fn walk(&mut self, value: &Bound<'py, PyAny>, depth: usize, h: &mut TeeHasher) -> bool {
        if !self.count() {
            return false;
        }
        if let Some(ok) = self.exact_scalar(value, h) {
            return ok;
        }
        let py = value.py();
        let ptr = value.as_ptr();
        let vid = ptr as usize;

        // Fast path: exact `dict` / `list` / `tuple` (C-API loops, zero Bound churn).
        if value.is_exact_instance_of::<PyList>() {
            if depth >= MAX_DEPTH || !self.push_path(vid) {
                if self.plain_only {
                    return false;
                }
                self.is_plain = false;
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            }
            // SAFETY: exact `list`; in `plain_only` mode no Python code runs, and
            // in general mode we borrow an owned `Bound` per item so mutation cannot
            // invalidate the pointer mid-iteration.
            let n = unsafe { ffi::PyList_GET_SIZE(ptr) } as usize;
            h.push(b'L');
            h.write_len(n);
            let ok = if self.plain_only {
                let mut all_ok = true;
                for i in 0..n {
                    // SAFETY: exact list, no Python code executes in plain_only walk.
                    let item =
                        unsafe { Bound::from_borrowed_ptr(py, ffi::PyList_GET_ITEM(ptr, i as _)) };
                    if !self.walk(&item, depth + 1, h) {
                        all_ok = false;
                        break;
                    }
                }
                all_ok
            } else {
                let list = unsafe { value.cast_unchecked::<PyList>() };
                let mut all_ok = true;
                for item in list.iter() {
                    if !self.walk(&item, depth + 1, h) {
                        all_ok = false;
                        break;
                    }
                }
                all_ok
            };
            self.pop_path();
            return ok;
        }

        if value.is_exact_instance_of::<PyTuple>() {
            if depth >= MAX_DEPTH || !self.push_path(vid) {
                if self.plain_only {
                    return false;
                }
                self.is_plain = false;
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            }
            let n = unsafe { ffi::PyTuple_GET_SIZE(ptr) } as usize;
            h.push(b'T');
            h.write_len(n);
            let mut ok = true;
            for i in 0..n {
                // SAFETY: exact immutable tuple, `i < n`.
                let item =
                    unsafe { Bound::from_borrowed_ptr(py, ffi::PyTuple_GET_ITEM(ptr, i as _)) };
                if !self.walk(&item, depth + 1, h) {
                    ok = false;
                    break;
                }
            }
            self.pop_path();
            return ok;
        }

        if value.is_exact_instance_of::<PyDict>() {
            if depth >= MAX_DEPTH || !self.push_path(vid) {
                if self.plain_only {
                    return false;
                }
                self.is_plain = false;
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            }
            let n = unsafe { ffi::PyDict_Size(ptr) } as usize;
            h.push(b'D');
            h.write_len(n);
            let ok = if self.plain_only {
                let mut pos: ffi::Py_ssize_t = 0;
                let mut k_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                let mut v_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                let mut all_ok = true;
                // SAFETY: exact `dict`, no Python code executes in `plain_only` mode.
                while unsafe { ffi::PyDict_Next(ptr, &mut pos, &mut k_ptr, &mut v_ptr) } != 0 {
                    let k = unsafe { Bound::from_borrowed_ptr(py, k_ptr) };
                    let v = unsafe { Bound::from_borrowed_ptr(py, v_ptr) };
                    if !self.walk(&k, depth + 1, h) || !self.walk(&v, depth + 1, h) {
                        all_ok = false;
                        break;
                    }
                }
                all_ok
            } else {
                let dict = unsafe { value.cast_unchecked::<PyDict>() };
                let mut all_ok = true;
                for (k, v) in dict.iter() {
                    if !self.walk(&k, depth + 1, h) || !self.walk(&v, depth + 1, h) {
                        all_ok = false;
                        break;
                    }
                }
                all_ok
            };
            self.pop_path();
            return ok;
        }

        // Everything below is NOT plain data.
        if self.plain_only {
            return false;
        }
        self.is_plain = false;
        self.walk_general(value, depth, h)
    }

    /// General structural walk for non-plain values (subclasses, sets,
    /// value leaves, `STATE_MARKER` objects, and opaque objects).
    fn walk_general(&mut self, value: &Bound<'py, PyAny>, depth: usize, h: &mut TeeHasher) -> bool {
        // Exact `_VALUE_LEAVES` (`Decimal`, `date`, `datetime`, `time`, `timedelta`, `UUID`)
        if let Some(ok) = self.hash_value_leaf(value, h) {
            return ok;
        }

        // `set` / `frozenset` (exact or subclass): order-independent canonical hash
        if value.is_instance_of::<PySet>() || value.is_instance_of::<PyFrozenSet>() {
            let vid = value.as_ptr() as usize;
            if depth >= MAX_DEPTH || !self.push_path(vid) {
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            }
            let Ok(iter) = value.try_iter() else {
                self.pop_path();
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            };
            let mut member_hashes: Vec<[u8; 16]> = Vec::new();
            for item_res in iter {
                let Ok(item) = item_res else {
                    self.pop_path();
                    return false;
                };
                let mut mh = TeeHasher::new();
                mh.push(DOMAIN);
                mh.push(b'm');
                if !self.walk(&item, depth + 1, &mut mh) {
                    self.pop_path();
                    return false;
                }
                member_hashes.push(mh.finish());
            }
            self.pop_path();
            member_hashes.sort_unstable();
            h.push(b'S');
            h.write_len(member_hashes.len());
            for mh in &member_hashes {
                h.write(mh);
            }
            return true;
        }

        // Scalar subclasses (`SafeString`, `IntEnum`, custom `str`/`int`/`float`/`bytes`)
        if value.is_instance_of::<PyString>()
            || value.is_instance_of::<PyInt>()
            || value.is_instance_of::<PyFloat>()
            || value.is_instance_of::<PyBytes>()
        {
            return self.hash_scalar_subclass(value, h);
        }

        // Container subclasses (`KeyedList`, `OrderedDict`, `namedtuple`, etc.)
        if value.is_instance_of::<PyDict>() {
            return self.walk_dict_with_fields(value, depth, h, None);
        }
        if value.is_instance_of::<PyList>() {
            let vid = value.as_ptr() as usize;
            if depth >= MAX_DEPTH || !self.push_path(vid) {
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            }
            let Ok(list) = value.cast::<PyList>() else {
                self.pop_path();
                return false;
            };
            h.push(b'L');
            h.write_len(list.len());
            let mut ok = true;
            for item in list.iter() {
                if !self.walk(&item, depth + 1, h) {
                    ok = false;
                    break;
                }
            }
            self.pop_path();
            return ok;
        }
        if value.is_instance_of::<PyTuple>() {
            let vid = value.as_ptr() as usize;
            if depth >= MAX_DEPTH || !self.push_path(vid) {
                h.push(b'I');
                h.write(&(vid as u64).to_le_bytes());
                return true;
            }
            let Ok(tuple) = value.cast::<PyTuple>() else {
                self.pop_path();
                return false;
            };
            h.push(b'T');
            h.write_len(tuple.len());
            let mut ok = true;
            for item in tuple.iter() {
                if !self.walk(&item, depth + 1, h) {
                    ok = false;
                    break;
                }
            }
            self.pop_path();
            return ok;
        }

        // `STATE_MARKER` (`_djust_fingerprint_state`, e.g. `BoundComponent`)
        let ty = value.get_type();
        let is_state_marked = ty
            .getattr("_djust_fingerprint_state")
            .ok()
            .and_then(|flag| flag.is_truthy().ok())
            .unwrap_or(false);
        if is_state_marked {
            let fields: Option<Vec<String>> = ty
                .getattr("fingerprint_fields")
                .ok()
                .filter(|f| !f.is_none())
                .and_then(|f| {
                    if let Ok(s) = f.extract::<String>() {
                        Some(vec![s])
                    } else {
                        f.extract::<Vec<String>>().ok()
                    }
                });
            let inner = value.getattr("state").unwrap_or_else(|_| value.clone());
            if inner.is_instance_of::<PyDict>() {
                return self.walk_dict_with_fields(&inner, depth, h, fields.as_deref());
            }
            if inner.is_instance_of::<PyList>()
                || inner.is_instance_of::<PyTuple>()
                || inner.is_instance_of::<PySet>()
                || inner.is_instance_of::<PyFrozenSet>()
            {
                return self.walk_general(&inner, depth, h);
            }
            return self.hash_leaf_only(&inner, h);
        }

        // Anything else (Django Model, QuerySet, Form, arbitrary object): identity serial.
        self.hash_opaque_object(value, h)
    }

    fn walk_dict_with_fields(
        &mut self,
        value: &Bound<'py, PyAny>,
        depth: usize,
        h: &mut TeeHasher,
        fields: Option<&[String]>,
    ) -> bool {
        let vid = value.as_ptr() as usize;
        if depth >= MAX_DEPTH || !self.push_path(vid) {
            h.push(b'I');
            h.write(&(vid as u64).to_le_bytes());
            return true;
        }
        let Ok(dict) = value.cast::<PyDict>() else {
            self.pop_path();
            return false;
        };
        h.push(b'D');
        h.write_len(dict.len());
        let mut ok = true;
        for (k, v) in dict.iter() {
            if !self.walk(&k, depth + 1, h) {
                ok = false;
                break;
            }
            let walk_structurally = match fields {
                None => true,
                Some(allowed) => k
                    .extract::<&str>()
                    .ok()
                    .is_some_and(|ks| allowed.iter().any(|f| f == ks)),
            };
            if walk_structurally {
                if !self.walk(&v, depth + 1, h) {
                    ok = false;
                    break;
                }
            } else if !self.hash_leaf_only(&v, h) {
                ok = false;
                break;
            }
        }
        self.pop_path();
        ok
    }
}

/// Combine a contiguous byte slice of 16-byte row digests into the root list
/// 16-byte digest (`DOMAIN + b'R' + len(n) + row_digests`).
#[inline]
pub fn combine_row_digests_bytes(row_digests: &[u8]) -> Option<[u8; 16]> {
    if !row_digests.len().is_multiple_of(16) {
        return None;
    }
    let n = row_digests.len() / 16;
    let mut h = TeeHasher::new();
    h.push(DOMAIN);
    h.push(b'R');
    h.write_len(n);
    h.write(row_digests);
    Some(h.finish())
}

/// Internal digest result: `(digest_16b, nodes_used, is_plain, row_digests)`.
pub type StructuralDigestTuple = ([u8; 16], i64, bool, Option<Vec<u8>>);

/// PyO3 return tuple for [`structural_digest`].
pub type PyStructuralDigest<'py> = (Bound<'py, PyBytes>, i64, bool, Option<Bound<'py, PyBytes>>);

/// Internal helper shared by [`digest_value`] (`plain_only = true`) and
/// [`digest_structural_value`] (`plain_only = false`).
fn digest_value_impl(
    value: &Bound<'_, PyAny>,
    budget: i64,
    want_rows: bool,
    plain_only: bool,
    identity_fn: Option<&Bound<'_, PyAny>>,
) -> Option<StructuralDigestTuple> {
    let exact_list = value.is_exact_instance_of::<PyList>();
    let exact_dict = value.is_exact_instance_of::<PyDict>();
    let exact_tuple = value.is_exact_instance_of::<PyTuple>();

    if plain_only && !(exact_list || exact_dict || exact_tuple) {
        return None;
    }

    let is_list = exact_list || (!plain_only && value.is_instance_of::<PyList>());
    let mut state = WalkState {
        used: 0,
        budget,
        bool_as_int: SABOTAGE.load(Ordering::Relaxed) == 1,
        plain_only,
        is_plain: exact_list || exact_dict || exact_tuple,
        path_ids: [0; MAX_DEPTH],
        path_len: 0,
        rich: None,
        identity_fn,
    };

    if is_list {
        if !state.count() {
            return None;
        }
        let ptr = value.as_ptr();
        let py = value.py();
        let vid = ptr as usize;
        let _ = state.push_path(vid);
        let n = unsafe { ffi::PyList_GET_SIZE(ptr) } as usize;
        let mut rows = Vec::with_capacity(n * 16);
        let mut rh = TeeHasher::new();
        if exact_list && plain_only {
            for i in 0..n {
                let item =
                    unsafe { Bound::from_borrowed_ptr(py, ffi::PyList_GET_ITEM(ptr, i as _)) };
                rh.clear();
                rh.push(DOMAIN);
                rh.push(b'r');
                if !state.walk(&item, 1, &mut rh) {
                    return None;
                }
                rows.extend_from_slice(&rh.finish_ref());
            }
        } else {
            let Ok(list) = value.cast::<PyList>() else {
                return None;
            };
            for item in list.iter() {
                rh.clear();
                rh.push(DOMAIN);
                rh.push(b'r');
                if !state.walk(&item, 1, &mut rh) {
                    return None;
                }
                rows.extend_from_slice(&rh.finish_ref());
            }
        }
        state.pop_path();
        let digest = combine_row_digests_bytes(&rows)?;
        return Some((
            digest,
            state.used,
            state.is_plain,
            want_rows.then_some(rows),
        ));
    }

    if !plain_only {
        // Must be a structural container or `STATE_MARKER` object.
        let is_container = exact_dict
            || exact_tuple
            || value.is_instance_of::<PyDict>()
            || value.is_instance_of::<PyTuple>()
            || value.is_instance_of::<PySet>()
            || value.is_instance_of::<PyFrozenSet>()
            || value
                .get_type()
                .getattr("_djust_fingerprint_state")
                .ok()
                .and_then(|f| f.is_truthy().ok())
                .unwrap_or(false);
        if !is_container {
            return None;
        }
    }

    let mut h = TeeHasher::new();
    h.push(DOMAIN);
    if !state.walk(value, 0, &mut h) {
        return None;
    }
    Some((h.finish(), state.used, state.is_plain, None))
}

/// The native digest of a plain-data root, its node count, and (for a root
/// list, when asked) the items' digests end to end. `None` when the value is
/// not plain data or has more than `budget` nodes.
pub fn digest_value(
    value: &Bound<'_, PyAny>,
    budget: i64,
    want_rows: bool,
) -> Option<([u8; 16], i64, Option<Vec<u8>>)> {
    let (digest, used, _, rows) = digest_value_impl(value, budget, want_rows, true, None)?;
    Some((digest, used, rows))
}

/// Full structural digest of ANY container or `STATE_MARKER` object without
/// allocating intermediate Python tuple trees (#4528). Returns
/// `(digest, nodes_used, is_plain, row_digests)`, or `None` on budget
/// exhaustion or for a non-container scalar root.
pub fn digest_structural_value(
    value: &Bound<'_, PyAny>,
    budget: i64,
    want_rows: bool,
    identity_fn: Option<&Bound<'_, PyAny>>,
) -> Option<StructuralDigestTuple> {
    digest_value_impl(value, budget, want_rows, false, identity_fn)
}

/// `plain_digest(value, budget, rows=False) -> (digest, nodes, row_digests) | None`.
///
/// See the module docs. `row_digests` is one `bytes` of 16 bytes per item of
/// a root list when `rows` is true, else `None`.
#[pyfunction]
#[pyo3(signature = (value, budget, rows=false))]
pub fn plain_digest<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    budget: i64,
    rows: bool,
) -> Option<(Bound<'py, PyBytes>, i64, Option<Bound<'py, PyBytes>>)> {
    let (digest, used, row_digests) = digest_value(value, budget, rows)?;
    Some((
        PyBytes::new(py, &digest),
        used,
        row_digests.map(|r| PyBytes::new(py, &r)),
    ))
}

/// `structural_digest(value, budget, rows=False, identity_fn=None) -> (digest, nodes, is_plain, row_digests) | None`.
///
/// Walks any Python container (`dict`, `list`, `tuple`, `set`, `frozenset`,
/// subclasses, `STATE_MARKER`) directly in Rust without allocating Python
/// tuple trees (#4528). Returns `None` when `budget` is exceeded or when
/// `value` is a non-container scalar root.
#[pyfunction]
#[pyo3(signature = (value, budget, rows=false, identity_fn=None))]
pub fn structural_digest<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    budget: i64,
    rows: bool,
    identity_fn: Option<&Bound<'py, PyAny>>,
) -> Option<PyStructuralDigest<'py>> {
    let (digest, used, is_plain, row_digests) =
        digest_structural_value(value, budget, rows, identity_fn)?;
    Some((
        PyBytes::new(py, &digest),
        used,
        is_plain,
        row_digests.map(|r| PyBytes::new(py, &r)),
    ))
}

/// `digest_row(value, budget, identity_fn=None) -> (digest_16b, nodes, is_plain) | None`.
///
/// Computes the exact per-row 16-byte digest (domain `0xD1`, tag `b'r'`, depth 1)
/// matching one slot of [`plain_digest`] / [`structural_digest`] for a root list.
/// Used by `KeyedList` to incrementally re-hash only changed rows in O(1).
#[pyfunction]
#[pyo3(signature = (value, budget, identity_fn=None))]
pub fn digest_row<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    budget: i64,
    identity_fn: Option<&Bound<'py, PyAny>>,
) -> Option<(Bound<'py, PyBytes>, i64, bool)> {
    let mut state = WalkState {
        used: 0,
        budget,
        bool_as_int: SABOTAGE.load(Ordering::Relaxed) == 1,
        plain_only: false,
        is_plain: true,
        path_ids: [0; MAX_DEPTH],
        path_len: 0,
        rich: None,
        identity_fn,
    };
    let mut rh = TeeHasher::new();
    rh.push(DOMAIN);
    rh.push(b'r');
    if !state.walk(value, 1, &mut rh) {
        return None;
    }
    Some((PyBytes::new(py, &rh.finish()), state.used, state.is_plain))
}

/// `combine_row_digests(row_digests) -> bytes | None`.
///
/// Combines a flat byte buffer (`bytes` or `bytearray`) of 16-byte row digests
/// into the exact root-list 16-byte digest in O(n) with zero Python object
/// traversal (~3 µs per 1,000 rows).
#[pyfunction]
pub fn combine_row_digests<'py>(
    py: Python<'py>,
    row_digests: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyBytes>>> {
    if let Ok(b) = row_digests.cast::<PyBytes>() {
        return Ok(combine_row_digests_bytes(b.as_bytes()).map(|d| PyBytes::new(py, &d)));
    }
    if let Ok(ba) = row_digests.cast::<PyByteArray>() {
        // SAFETY: GIL is held and `combine_row_digests_bytes` executes no Python code.
        let slice = unsafe { ba.as_bytes() };
        return Ok(combine_row_digests_bytes(slice).map(|d| PyBytes::new(py, &d)));
    }
    Err(pyo3::exceptions::PyTypeError::new_err(
        "row_digests must be bytes or bytearray",
    ))
}

/// `digest_list_rows(list, budget, identity_fn=None) -> (digest_16b, total_nodes, row_digests, row_plain, row_nodes) | None`.
///
/// Single-pass Rust walk over a `list` (or `KeyedList`) that returns everything
/// `KeyedList` needs to initialize its incremental digest cache without a
/// per-row Python loop (#4528):
/// * `digest_16b`: exact root list 16-byte digest
/// * `total_nodes`: total budget units consumed (`1 + sum(row_nodes)`)
/// * `row_digests`: `16 * n` flat bytes
/// * `row_plain`: `n` bytes (`1` if row is strictly plain data, `0` otherwise)
/// * `row_nodes`: per-row node counts (`Vec<i64>`)
#[pyfunction]
#[pyo3(signature = (value, budget, identity_fn=None))]
#[allow(clippy::type_complexity)]
pub fn digest_list_rows<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    budget: i64,
    identity_fn: Option<&Bound<'py, PyAny>>,
) -> Option<(
    Bound<'py, PyBytes>,
    i64,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Vec<i64>,
)> {
    let list = value.cast::<PyList>().ok()?;
    let n = list.len();
    let mut state = WalkState {
        used: 0,
        budget,
        bool_as_int: SABOTAGE.load(Ordering::Relaxed) == 1,
        plain_only: false,
        is_plain: true,
        path_ids: [0; MAX_DEPTH],
        path_len: 0,
        rich: None,
        identity_fn,
    };
    if !state.count() {
        return None;
    }
    let _ = state.push_path(value.as_ptr() as usize);
    let mut rows = Vec::with_capacity(n * 16);
    let mut row_plain = Vec::with_capacity(n);
    let mut row_nodes = Vec::with_capacity(n);
    let mut rh = TeeHasher::new();
    for item in list.iter() {
        let before_used = state.used;
        state.is_plain = true;
        rh.clear();
        rh.push(DOMAIN);
        rh.push(b'r');
        if !state.walk(&item, 1, &mut rh) {
            return None;
        }
        rows.extend_from_slice(&rh.finish_ref());
        row_plain.push(u8::from(state.is_plain));
        row_nodes.push(state.used - before_used);
    }
    state.pop_path();
    let digest = combine_row_digests_bytes(&rows)?;
    Some((
        PyBytes::new(py, &digest),
        state.used,
        PyBytes::new(py, &rows),
        PyBytes::new(py, &row_plain),
        row_nodes,
    ))
}

/// The indices whose 16-byte digests differ between two `row_digests`, or
/// `None` when the two do not hold the same number of rows.
#[pyfunction]
pub fn digest_rows_changed(a: &[u8], b: &[u8]) -> Option<Vec<usize>> {
    if a.len() != b.len() || !a.len().is_multiple_of(16) {
        return None;
    }
    Some(
        a.as_chunks::<16>()
            .0
            .iter()
            .zip(b.as_chunks::<16>().0.iter())
            .enumerate()
            .filter(|(_, (x, y))| x != y)
            .map(|(i, _)| i)
            .collect(),
    )
}

/// Classify a change between two flat 16-byte-per-row digest buffers (#4528).
///
/// Returns:
/// * `("replace", 0, 0, changed_indices)` when lengths match and at most 25% of rows changed;
/// * `("insert", index, count, [])` for a single contiguous insertion of `count` rows at `index`;
/// * `("remove", index, count, [])` for a single contiguous removal of `count` rows at `index`;
/// * `None` for any larger or more complex structural change (caller sends full list).
#[pyfunction]
pub fn digest_rows_diff(pre: &[u8], post: &[u8]) -> Option<(String, usize, usize, Vec<usize>)> {
    if !pre.len().is_multiple_of(16) || !post.len().is_multiple_of(16) {
        return None;
    }
    let pre_chunks = pre.as_chunks::<16>().0;
    let post_chunks = post.as_chunks::<16>().0;
    let pre_n = pre_chunks.len();
    let post_n = post_chunks.len();

    if pre_n == post_n {
        let mut changed = Vec::new();
        let max_changed = post_n / 4;
        for (i, (a, b)) in pre_chunks.iter().zip(post_chunks.iter()).enumerate() {
            if a != b {
                changed.push(i);
                if changed.len() > max_changed {
                    return None;
                }
            }
        }
        return Some(("replace".to_string(), 0, 0, changed));
    }

    if post_n > pre_n {
        let count = post_n - pre_n;
        if 4 * count > post_n.max(4) {
            return None;
        }
        let mut prefix = 0;
        while prefix < pre_n && pre_chunks[prefix] == post_chunks[prefix] {
            prefix += 1;
        }
        let mut suffix = 0;
        let max_suffix = pre_n - prefix;
        while suffix < max_suffix
            && pre_chunks[pre_n - 1 - suffix] == post_chunks[post_n - 1 - suffix]
        {
            suffix += 1;
        }
        if prefix + suffix == pre_n {
            return Some(("insert".to_string(), prefix, count, Vec::new()));
        }
        return None;
    }

    // pre_n > post_n: pure single contiguous removal check
    let count = pre_n - post_n;
    if 4 * count > pre_n.max(4) {
        return None;
    }
    let mut prefix = 0;
    while prefix < post_n && pre_chunks[prefix] == post_chunks[prefix] {
        prefix += 1;
    }
    let mut suffix = 0;
    let max_suffix = post_n - prefix;
    while suffix < max_suffix && pre_chunks[pre_n - 1 - suffix] == post_chunks[post_n - 1 - suffix]
    {
        suffix += 1;
    }
    if prefix + suffix == post_n {
        return Some(("remove".to_string(), prefix, count, Vec::new()));
    }
    None
}

/// Oracle sabotage (tests only): 1 hashes `bool` as `int`, 0 restores.
#[pyfunction]
pub fn _set_plain_digest_sabotage(mode: u8) {
    SABOTAGE.store(mode, Ordering::Relaxed);
}

#[cfg(test)]
mod tests {
    //! Run with `cargo test -p djust_live --no-default-features fingerprint`.
    use super::*;

    fn digest(py: Python<'_>, src: &str) -> Option<[u8; 16]> {
        let value = py
            .eval(&std::ffi::CString::new(src).unwrap(), None, None)
            .unwrap();
        digest_value(&value, 20_000, false).map(|d| d.0)
    }

    fn structural(py: Python<'_>, src: &str) -> Option<([u8; 16], i64, bool)> {
        let value = py
            .eval(&std::ffi::CString::new(src).unwrap(), None, None)
            .unwrap();
        digest_structural_value(&value, 20_000, false, None).map(|(d, u, p, _)| (d, u, p))
    }

    #[test]
    fn equal_values_have_equal_digests() {
        Python::initialize();
        Python::attach(|py| {
            for src in [
                "[{'a': 1, 'b': [1, 2.5, None]}]",
                "{'k': ('x', b'y', True)}",
                "('\\ud800', 2**100, -2**70)",
            ] {
                assert_eq!(digest(py, src), digest(py, src), "{src}");
                assert!(digest(py, src).is_some(), "{src}");
                // structural_digest agrees bit-for-bit on plain values
                assert_eq!(digest(py, src), structural(py, src).map(|s| s.0), "{src}");
                assert_eq!(structural(py, src).map(|s| s.2), Some(true), "{src}");
            }
        });
    }

    #[test]
    fn values_that_compare_equal_across_types_differ() {
        Python::initialize();
        Python::attach(|py| {
            let groups: &[&[&str]] = &[
                &["[1]", "[True]", "[1.0]", "['1']", "[b'1']"],
                &["[0.0]", "[-0.0]", "[0]", "[False]", "[None]", "['']"],
                &["[[1]]", "[(1,)]", "[{1: 1}]"],
                &["{'a': 1, 'b': 2}", "{'b': 2, 'a': 1}", "{'a': 2, 'b': 1}"],
                &[
                    "[2**64]",
                    "[2**64 + 1]",
                    "[-2**64]",
                    "[2**63 - 1]",
                    "[-2**63]",
                ],
                &["['ab', 'c']", "['a', 'bc']", "['abc']"],
                &["['\\ud800']", "['\\ud801']", "['\\u00e9']", "['e']"],
            ];
            for group in groups {
                let digests: Vec<_> = group.iter().map(|s| digest(py, s).unwrap()).collect();
                for i in 0..digests.len() {
                    for j in (i + 1)..digests.len() {
                        assert_ne!(digests[i], digests[j], "{} vs {}", group[i], group[j]);
                    }
                }
            }
        });
    }

    #[test]
    fn what_is_not_plain_data_is_refused() {
        Python::initialize();
        Python::attach(|py| {
            for src in [
                "[{1, 2}]",
                "[frozenset()]",
                "[object()]",
                "1",
                "'root str'",
                "[type('S', (str,), {})('x')]",
                "{(1, frozenset()): 1}",
            ] {
                assert!(digest(py, src).is_none(), "{src}");
            }
        });
    }

    #[test]
    fn structural_digest_handles_rich_types_and_marks_not_plain() {
        Python::initialize();
        Python::attach(|py| {
            let ns = PyDict::new(py);
            py.run(
                c"
import datetime, decimal, uuid
a = [{'p': decimal.Decimal('1.50'), 'd': datetime.date(2026, 1, 1), 't': datetime.datetime(2026, 1, 1, 12, 0), 'u': uuid.UUID(int=7), 'tags': {'x', 'y'}}]
b = [{'p': decimal.Decimal('1.50'), 'd': datetime.date(2026, 1, 1), 't': datetime.datetime(2026, 1, 1, 12, 0), 'u': uuid.UUID(int=7), 'tags': {'y', 'x'}}]
c = [{'p': decimal.Decimal('1.5'), 'd': datetime.date(2026, 1, 1), 't': datetime.datetime(2026, 1, 1, 12, 0), 'u': uuid.UUID(int=7), 'tags': {'x', 'y'}}]
d = [{'p': decimal.Decimal('1.50'), 'd': datetime.date(2026, 1, 1), 't': datetime.datetime(2026, 1, 1, 12, 0, fold=1), 'u': uuid.UUID(int=7), 'tags': {'x', 'y'}}]
",
                None,
                Some(&ns),
            )
            .unwrap();
            let va = ns.get_item("a").unwrap().unwrap();
            let vb = ns.get_item("b").unwrap().unwrap();
            let vc = ns.get_item("c").unwrap().unwrap();
            let vd = ns.get_item("d").unwrap().unwrap();

            let (da, _, pa, ra) = digest_structural_value(&va, 20_000, true, None).unwrap();
            let (db, _, pb, rb) = digest_structural_value(&vb, 20_000, true, None).unwrap();
            let (dc, _, pc, _) = digest_structural_value(&vc, 20_000, false, None).unwrap();
            let (dd, _, pd, _) = digest_structural_value(&vd, 20_000, false, None).unwrap();

            assert!(!pa && !pb && !pc && !pd);
            assert_eq!(da, db);
            assert_eq!(ra, rb);
            assert_ne!(da, dc); // Decimal("1.50") != Decimal("1.5")
            assert_ne!(da, dd); // fold=0 != fold=1
        });
    }

    #[test]
    fn incremental_row_digest_matches_full_list_digest() {
        Python::initialize();
        Python::attach(|py| {
            let rows = py
                .eval(
                    c"[{'id': 1, 'q': 10}, {'id': 2, 'q': 20}, {'id': 3, 'q': 30}]",
                    None,
                    None,
                )
                .unwrap();
            let (full_d, _, full_plain, full_rows) =
                digest_structural_value(&rows, 20_000, true, None).unwrap();
            assert!(full_plain);
            let mut combined = Vec::new();
            let list = rows.cast::<PyList>().unwrap();
            for item in list.iter() {
                let (rd, _, rp) = digest_row(py, &item, 20_000, None).unwrap();
                assert!(rp);
                combined.extend_from_slice(rd.as_bytes());
            }
            assert_eq!(combined, full_rows.unwrap());
            assert_eq!(combine_row_digests_bytes(&combined).unwrap(), full_d);
        });
    }

    #[test]
    fn the_depth_cap_and_the_budget_refuse_as_python_truncates() {
        Python::initialize();
        Python::attach(|py| {
            // A root list plus 31 nested lists: the deepest is at depth 31.
            let ok = format!("{}{}", "[".repeat(32), "]".repeat(32));
            assert!(digest(py, &ok).is_some());
            let deep = format!("{}{}", "[".repeat(33), "]".repeat(33));
            assert!(digest(py, &deep).is_none());
            // structural_digest handles depth 33 by id and marks is_plain = false
            assert_eq!(structural(py, &deep).map(|s| s.2), Some(false));
            let value = py.eval(c"[1, 2, 3]", None, None).unwrap();
            assert_eq!(digest_value(&value, 4, false).map(|d| d.1), Some(4));
            assert!(digest_value(&value, 3, false).is_none());
            assert!(digest_structural_value(&value, 3, false, None).is_none());
        });
    }

    #[test]
    fn row_digests_name_the_changed_rows_and_diff_classifies_insert_remove() {
        Python::initialize();
        Python::attach(|py| {
            let a = py
                .eval(c"[{'q': i} for i in range(20)]", None, None)
                .unwrap();
            let b = py
                .eval(
                    c"[{'q': 99 if i == 5 else i} for i in range(20)]",
                    None,
                    None,
                )
                .unwrap();
            let ins = py
                .eval(c"[{'q': -1}] + [{'q': i} for i in range(20)]", None, None)
                .unwrap();
            let rem = py
                .eval(c"[{'q': i} for i in range(20) if i != 7]", None, None)
                .unwrap();

            let (da, _, ra) = digest_value(&a, 2000, true).unwrap();
            let (db, _, rb) = digest_value(&b, 2000, true).unwrap();
            let (_, _, rins) = digest_value(&ins, 2000, true).unwrap();
            let (_, _, rrem) = digest_value(&rem, 2000, true).unwrap();
            let ra = ra.unwrap();
            let rb = rb.unwrap();
            let rins = rins.unwrap();
            let rrem = rrem.unwrap();

            assert_ne!(da, db);
            assert_eq!(digest_rows_changed(&ra, &rb), Some(vec![5]));
            assert_eq!(
                digest_rows_diff(&ra, &rb),
                Some(("replace".to_string(), 0, 0, vec![5]))
            );
            assert_eq!(
                digest_rows_diff(&ra, &rins),
                Some(("insert".to_string(), 0, 1, vec![]))
            );
            assert_eq!(
                digest_rows_diff(&ra, &rrem),
                Some(("remove".to_string(), 7, 1, vec![]))
            );
            assert_eq!(digest_value(&a, 2000, false).unwrap().0, da);
            assert_eq!(digest_rows_changed(&[0; 16], &[0; 32]), None);
        });
    }
}

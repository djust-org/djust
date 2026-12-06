//! `type_version_tag(cls)`: CPython's per-type version tag (#4400).
//!
//! CPython gives a class a version tag (`tp_version_tag`) when its attributes
//! are looked up through the type cache, and resets it, for the class and
//! every subclass, whenever an attribute of the class or of any base is set or
//! deleted, or `__bases__` is reassigned (`PyType_Modified`). A tag is never
//! reused. `ClassSnapshot.fresh` compares the tag it recorded with the current
//! one instead of copying and comparing every class dictionary in the MRO on
//! each check; a different or missing tag sends it to the full comparison.

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::PyType;

/// The class's version tag, or 0 when it has none (CPython assigns none to a
/// class past its modification limit). A class with no tag yet is given one
/// by a type-cache lookup first.
#[pyfunction]
pub fn type_version_tag(cls: &Bound<'_, PyType>) -> u32 {
    let read = |ty: &Bound<'_, PyType>| -> u32 {
        // SAFETY: `as_type_ptr` points at a live type object for the lifetime
        // of `ty`; `tp_version_tag` is a plain integer field.
        unsafe { (*ty.as_type_ptr()).tp_version_tag }
    };
    let tag = read(cls);
    if tag != 0 {
        return tag;
    }
    // A missing attribute is looked up through the type cache, which assigns
    // a tag where CPython can; the miss itself is the expected answer.
    let _ = cls.getattr(intern!(cls.py(), "__djust_type_version_probe__"));
    read(cls)
}

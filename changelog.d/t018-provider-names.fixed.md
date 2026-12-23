- **`djust.T018` and `djust_typecheck` no longer call a framework mixin's own
  template names undefined.** Names that a mixin's context provider renders,
  such as `draft_key` from `DraftModeMixin`, now count as defined.

- **A view's context now wins over context processors in the djust template backend, as in Django.** A plain
  Django view that passed `user`, `messages`, `perms`, `request` or any other name a processor also
  supplies got the processor's value: `DetailView(model=User)` showed the logged-in user instead of the
  requested one.

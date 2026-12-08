# Context Rubric — `library_sdk`

- **Optimization Target:** Backwards-compatible public Python API, strict Pydantic v2 contracts, `mypy --strict` parity.
- **Priorities:**
  1. Explicit `__all__` exports and immutable/validated Pydantic models.
  2. No side effects on module import; pure deterministic helpers.
  3. Comprehensive unit tests covering edge cases and error types.

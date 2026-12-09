"""Authentication: accounts, Argon2id passwords, server-side sessions, CSRF.

- passwords.py  Argon2id hashing and the password policy.
- accounts.py   Email normalisation and the operator's account operations
                (owner connection only; used by manage.py).
- service.py    Sign-in, session lookup, sign-out and login throttling
                (runtime connection, querymind_app).
- web.py        FastAPI dependencies, cookies and the Origin/Host middleware.
- manage.py     python -m app.auth.manage: the only way to create accounts.
"""

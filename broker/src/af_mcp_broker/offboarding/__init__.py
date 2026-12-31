"""The offboarding sweep: removes the stored credentials of users who have left the platform (issue #751).

``decision`` holds the rules (who has left, and when their grace window has
run out); ``sweep`` finds the subjects with something stored, applies the
rules and removes what each departed subject holds, the way their own unlink
and an admin's token revocation would. The ``af-mcp-broker offboarding
sweep`` command (wiring/offboarding_job.py) runs one pass.
"""

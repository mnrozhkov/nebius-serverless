"""Project code for the fine-tune and evaluate pipeline.

The tasks send this package to their jobs with ``local_libs=["lib"]``,
and the jobs import it by name. Heavy libraries are imported inside the
functions, so ``pipeline.py`` imports this package without them.
"""

"""Private task lifecycle and framework bridges. No trainer imports required."""
# Import the required submodule directly; avoid cycles when legacy evaluator
# generators import training.origins during their own initialization.

"""Modular RC car controller package."""
# Hardware is initialized by the entry point, not when another tool imports a controller
# submodule.
# __init__.py marks this directory as a regular Python package. Python executes it when the
# package is first imported; the string above sets its __doc__. It does not automatically import
# or execute all the other files in the directory.

"""Series 5 training, labeling and evaluation regression tests."""
# Keep package discovery independent of optional model runtimes: importing the tests should not
# load checkpoints or contact a GPU.
# __init__.py marks this directory as a regular Python package. Python executes it when the
# package is first imported; the string above sets its __doc__. It does not automatically import
# or execute all the other files in the directory.

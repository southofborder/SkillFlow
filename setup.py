"""Use src as the physical root of the installed skillflow namespace."""
from setuptools import find_packages, setup

setup(packages=["skillflow", *("skillflow." + name for name in sorted(find_packages("src")))])

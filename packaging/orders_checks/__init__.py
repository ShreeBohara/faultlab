"""A private copy of the fixed orders checks, made when the package was built.

``referee/checks.py``, ``contracts/models.py`` and ``contracts/task_text.py`` are byte-for-byte copies of the files in
``backend/app`` of the FaultLab repository. Only ``faultlab.referee.legacy`` loads them; nothing else should.
"""

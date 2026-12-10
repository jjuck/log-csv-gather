from __future__ import annotations

import os

# run.bat 없이(스케줄러의 pythonw.exe 등) 실행될 때도 run.bat과 같은 환경을 맞춘다.
os.environ.setdefault("PYDANTIC_DISABLE_PLUGINS", "1")

from log_csv_gather.cli import main  # noqa: E402

raise SystemExit(main())

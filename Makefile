.PHONY: install backend frontend release-acceptance

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

# 联合发布验收端到端演练：先默认构建，再校验反馈台与业务入口两份清单。
release-acceptance:
	cd frontend && npm run build
	cd backend && RELEASE_ROOM_ROOT=runtime/release-room-e2e \
		.venv/bin/python -I tests/e2e_release_room.py

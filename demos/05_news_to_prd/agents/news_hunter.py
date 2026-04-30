#!/usr/bin/env python3
"""
News Hunter Agent - NewstoPRD Version

A WorkerAgent-based programmatic agent that periodically fetches news from Hacker News
and creates an independent project for each news item to trigger the PRD generation pipeline.

Extended from demo02, with additions:
- Each news item creates an independent project (context isolation)
- drop-on-overload concurrency strategy
- --run-once development mode
"""

from dotenv import load_dotenv
import pathlib
load_dotenv(pathlib.Path(__file__).parent.parent / ".env", override=True)

import asyncio
import argparse
import sys
import os
import uuid
from datetime import datetime

# Add tools and models directories to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import re

from openagents.agents.worker_agent import WorkerAgent
from openagents.models.event_context import EventContext, ChannelMessageContext
from tools.news_fetcher import fetch_hackernews_top, format_story


class NewsHunterAgent(WorkerAgent):
    """
    News Hunter Agent - Fetches news and creates projects to trigger PRD pipeline.
    
    Features:
    - Periodically fetches top news from Hacker News API
    - Deduplication mechanism to avoid reprocessing
    - Each news item creates an independent project (context isolation)
    - drop-on-overload: directly drops when at capacity
    - Supports --run-once development mode
    """
    
    default_agent_id = "news-hunter"
    
    def __init__(
        self,
        poll_interval_seconds: int = 300,
        max_news_per_poll: int = 1,
        run_once: bool = False,
    ):
        """
        Initialize News Hunter agent.
        
        Args:
            poll_interval_seconds: Interval for fetching news (seconds), default 300 (5 minutes)
            max_news_per_poll: Max news items to process per poll, default 1
            run_once: Whether to run only once (development mode)
        """
        super().__init__()
        self.poll_interval_seconds = poll_interval_seconds
        self.max_news_per_poll = max_news_per_poll
        self.run_once = run_once
        self.posted_urls = set()  # Set of processed URLs for deduplication
        self._hunting_task = None
        self._paused = True   # Start paused — only work when user explicitly commands
        # project_id -> created_at timestamp，用于自动清理超时项目
        self._active_projects: dict = {}
    
    async def on_startup(self):
        """Called when agent starts, begins background news fetching task."""
        print(f"[news-hunter] News Hunter connected! Waiting for user command (auto-fetch is paused).")
        print(f"[news-hunter] Poll interval: {self.poll_interval_seconds} seconds")
        print(f"[news-hunter] Max news per poll: {self.max_news_per_poll}")
        print(f"[news-hunter] Run once mode: {self.run_once}")
        self._hunting_task = asyncio.create_task(self._hunt_news_loop())
    
    async def _handle_command(self, text: str, reply_fn):
        """解析指令，通过 reply_fn 回复结果。只响应明确的关键词，忽略其他消息。"""
        t = text.lower().strip()

        # Stop / pause commands
        if any(kw in t for kw in ["stop", "停止", "pause", "暂停"]):
            self._paused = True
            await reply_fn("⏸️ 已暂停自动抓取新闻。发送 `start` 恢复。")
            return

        # Start / resume commands
        if any(kw in t for kw in ["start", "开始", "resume", "继续"]):
            self._paused = False
            await reply_fn("▶️ 已恢复自动抓取新闻。")
            return

        # Fetch / news commands — explicit user commands always work, pause only blocks auto-polling
        fetch_keywords = ["fetch", "抓取", "获取", "新闻", "prd", "生成"]
        if not any(kw in t for kw in fetch_keywords):
            return  # Ignore messages that aren't commands

        count = self.max_news_per_poll
        m = re.search(r"(\d+)\s*条", text)
        if m:
            count = min(int(m.group(1)), 10)

        # 静默执行，不发任何 pipeline-control 消息
        # router 的 "⏳ 开始处理: [title]" 就是用户看到的唯一确认
        processed = await self._fetch_and_process_news(count=count, skip_dedup=True)

        # 显式指令是一次性的，执行完自动重新暂停，防止自动轮询继续触发
        self._paused = True

        if processed == 0:
            # 只有失败时才通知用户
            await reply_fn("⚠️ 流水线启动失败，请检查 router 和其他 agent 是否正常运行。")

    async def on_channel_post(self, context: ChannelMessageContext):
        """监听 #general 频道的用户指令。只处理用户消息，忽略 agent 回复。"""
        # Only handle messages in #general from human users (QuickWorker)
        if context.channel != "general":
            return
        sender = context.incoming_event.source_id
        if not sender.startswith("QuickWorker"):
            return

        text = context.text.strip()
        print(f"[news-hunter] 收到用户指令: {text}")

        async def reply(msg: str):
            await self.post_to_channel("pipeline-control", msg)

        await self._handle_command(text, reply)

    async def on_direct(self, context: EventContext):
        """接收私信指令，触发流水线。"""
        text = context.text.strip()
        sender_id = context.incoming_event.source_id
        print(f"[news-hunter] 收到来自 {sender_id} 的私信指令: {text}")

        async def reply(msg: str):
            await self.send_direct(to=sender_id, text=msg)

        await self._handle_command(text, reply)

    async def on_shutdown(self):
        """Called when agent shuts down, cancels background task."""
        print("[news-hunter] Shutting down News Hunter...")
        if self._hunting_task:
            self._hunting_task.cancel()
            try:
                await self._hunting_task
            except asyncio.CancelledError:
                pass
        print("[news-hunter] News Hunter stopped.")
    
    async def _hunt_news_loop(self):
        """Background loop that periodically fetches and processes news."""
        # Wait for initialization to complete
        await asyncio.sleep(5)

        while True:
            try:
                if self._paused:
                    print("[news-hunter] Pipeline paused, skipping this round.")
                else:
                    await self._fetch_and_process_news(count=self.max_news_per_poll, skip_dedup=False)
            except Exception as e:
                print(f"[news-hunter] Error in hunt loop: {e}")
            
            # If run_once mode, exit after first poll
            if self.run_once:
                print("[news-hunter] Run-once mode: exiting after first poll")
                break
            
            await asyncio.sleep(self.poll_interval_seconds)
    
    async def _fetch_and_process_news(self, count: int = None, skip_dedup: bool = False) -> int:
        """Fetch news and create a project for each news item. Returns number processed."""
        await self._cleanup_stale_projects()
        print("[news-hunter] Fetching news from Hacker News...")

        fetch_count = count if count is not None else self.max_news_per_poll

        # 多取一些以便过滤
        stories = fetch_hackernews_top(count=max(fetch_count * 3, 10))

        if not stories:
            print("[news-hunter] No stories fetched.")
            return 0

        # 手动触发时跳过去重，确保每次都能拿到结果
        if skip_dedup:
            candidates = [s for s in stories if s.get("url")]
        else:
            candidates = [s for s in stories if s.get("url") and s["url"] not in self.posted_urls]

        if not candidates:
            print("[news-hunter] No stories to process.")
            return 0

        print(f"[news-hunter] Found {len(candidates)} stories to process.")

        stories_to_process = candidates[:fetch_count]

        processed = 0
        for story in stories_to_process:
            success = await self._create_project_for_story(story)
            if success:
                self.posted_urls.add(story["url"])
                processed += 1
            else:
                print(f"[news-hunter] Failed to create project for: {story.get('title', '')}")

        return processed
    
    async def _create_project_for_story(self, story: dict) -> bool:
        """
        Create a project for a news story to trigger the PRD pipeline.
        
        Args:
            story: Dict containing id, title, url, score
            
        Returns:
            Whether project was created successfully
        """
        import json
        import aiohttp
        
        # Generate run_id
        run_id = str(uuid.uuid4())
        
        # Build NewsPayload
        news_payload = {
            "run_id": run_id,
            "news_id": str(story.get("id", "")),
            "title": story.get("title", ""),
            "url": story.get("url", ""),
            "summary": "",  # MVP: allow empty
            "source": "hackernews",
            "published_at": datetime.now().isoformat(),
        }
        
        # Build project goal (use NEWS_JSON= prefix for router to parse)
        project_goal = f"NEWS_JSON={json.dumps(news_payload, ensure_ascii=False)}"
        
        # Build project name
        title_short = story.get("title", "Untitled")[:40]
        project_name = f"NewstoPRD: {title_short}"
        
        print(f"[news-hunter] Creating project for: {title_short}...")
        print(f"[news-hunter] run_id: {run_id}")
        
        try:
            # Use MCP protocol to call start_project tool
            async with aiohttp.ClientSession() as session:
                url = "http://localhost:8800/mcp"
                mcp_request = {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "id": 1,
                    "params": {
                        "name": "start_project",
                        "arguments": {
                            "template_id": "news_to_prd",
                            "goal": project_goal,
                            "name": project_name,
                        }
                    }
                }
                
                async with session.post(url, json=mcp_request) as resp:
                    result = await resp.json()
                    print(f"[news-hunter] MCP result: {result}")
                    
                    if resp.status == 200 and "result" in result:
                        content = result.get("result", {}).get("content", [])
                        if content and len(content) > 0:
                            text = content[0].get("text", "")
                            if "success': True" in text or "'success': True" in text:
                                # 提取 project_id 并记录创建时间
                                import ast
                                try:
                                    parsed = ast.literal_eval(text)
                                    project_id = parsed.get("data", {}).get("project_id")
                                    if project_id:
                                        self._active_projects[project_id] = datetime.now()
                                        print(f"[news-hunter] Tracking project: {project_id}")
                                except Exception:
                                    pass
                                print(f"[news-hunter] Project created successfully!")
                                return True

                    error_msg = str(result)
                    print(f"[news-hunter] Project creation failed: {error_msg}")
                    await self._notify_drop(story, error_msg)
                    return False
                
        except Exception as e:
            print(f"Error starting project: {e}")
            import traceback
            traceback.print_exc()
            print(f"[news-hunter] Error creating project: {e}")
            await self._notify_drop(story, str(e))
            return False
    
    async def _cleanup_stale_projects(self, timeout_minutes: int = 30):
        """停止超时未完成的项目，释放并发名额。"""
        import aiohttp
        now = datetime.now()
        stale = [
            pid for pid, created_at in list(self._active_projects.items())
            if (now - created_at).total_seconds() > timeout_minutes * 60
        ]
        for project_id in stale:
            try:
                async with aiohttp.ClientSession() as session:
                    mcp_request = {
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "id": 1,
                        "params": {
                            "name": "stop_project",
                            "arguments": {
                                "project_id": project_id,
                                "reason": "Auto-cleanup: project timed out"
                            }
                        }
                    }
                    async with session.post("http://localhost:8800/mcp", json=mcp_request) as resp:
                        result = await resp.json()
                        print(f"[news-hunter] Stopped stale project {project_id}: {result}")
            except Exception as e:
                print(f"[news-hunter] Failed to stop project {project_id}: {e}")
            del self._active_projects[project_id]

    async def _notify_drop(self, story: dict, reason: str):
        """
        Send drop notification to prd-pipeline channel.
        
        Args:
            story: The dropped news story
            reason: Reason for dropping
        """
        try:
            title = story.get("title", "Untitled")[:50]
            
            drop_message = f"[SKIPPED] {title}... - Reason: {reason}"
            
            # Use workspace API to post to channel
            ws = self.workspace()
            await ws.channel("prd-pipeline").post(drop_message)
            print(f"[news-hunter] Drop notification sent to prd-pipeline channel")
        except Exception as e:
            print(f"[news-hunter] Failed to send drop notification: {e}")


def parse_args():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="News Hunter Agent - Fetches news and triggers PRD pipeline"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        help="Poll interval in seconds (default: 300, i.e., 5 minutes)"
    )
    parser.add_argument(
        "--max-news",
        type=int,
        default=1,
        help="Max news per poll (default: 1)"
    )
    parser.add_argument(
        "--host",
        type=str,
        default="localhost",
        help="Network host (default: localhost)"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8800,
        help="Network port (default: 8800)"
    )
    parser.add_argument(
        "--run-once",
        action="store_true",
        help="Run once and exit (development mode)"
    )
    return parser.parse_args()


def main():
    """Main function, starts News Hunter agent."""
    args = parse_args()
    
    print("=" * 50)
    print("News Hunter Agent (NewstoPRD)")
    print("=" * 50)
    print(f"Host: {args.host}")
    print(f"Port: {args.port}")
    print(f"Poll Interval: {args.interval} seconds")
    print(f"Max News Per Poll: {args.max_news}")
    print(f"Run Once: {args.run_once}")
    print("=" * 50)
    
    # Create agent
    agent = NewsHunterAgent(
        poll_interval_seconds=args.interval,
        max_news_per_poll=args.max_news,
        run_once=args.run_once,
    )
    
    # Connect directly via gRPC (port 8900) to match how other agents connect
    agent.start(url=f"grpc://{args.host}:8900")
    
    # Wait for agent to stop
    agent.wait_for_stop()


if __name__ == "__main__":
    main()

import argparse
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass


from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from moomoo.common import ft_logger
from moomoo_mcp.services.base_service import MoomooService
from moomoo_mcp.services.market_data_service import MarketDataService
from moomoo_mcp.services.trade_service import TradeService

logger = logging.getLogger(__name__)


# Disable moomoo library console logging to prevent corruption of MCP stdout protocol
if hasattr(ft_logger, "logger") and hasattr(ft_logger.logger, "console_logger"):
    # Clear existing handlers
    ft_logger.logger.console_logger.handlers = []
    # Replace the internal consoleHandler reference with a NullHandler.
    # This ensures that when fontColor/info/error is called and it tries to re-add 
    # self.consoleHandler, it adds a harmless NullHandler instead of a StreamHandler.
    ft_logger.logger.consoleHandler = logging.NullHandler()


@dataclass
class AppContext:
    """Application context with typed dependencies."""
    moomoo_service: MoomooService
    trade_service: TradeService
    market_data_service: MarketDataService


def _auto_unlock_trade(trade_service: TradeService) -> None:
    """Attempt to auto-unlock trade using environment variables.

    Reads MOOMOO_TRADE_PASSWORD (plain text, preferred) or MOOMOO_TRADE_PASSWORD_MD5.
    Logs status and handles failures gracefully without crashing.
    """
    password = os.environ.get("MOOMOO_TRADE_PASSWORD")
    password_md5 = os.environ.get("MOOMOO_TRADE_PASSWORD_MD5")

    if not password and not password_md5:
        logger.info(
            "No trade password configured (MOOMOO_TRADE_PASSWORD or "
            "MOOMOO_TRADE_PASSWORD_MD5 not set). Running in SIMULATE-only mode."
        )
        return

    try:
        # Must fetch account list before unlock to initialize account context
        accounts = trade_service.get_accounts()
        logger.info(f"Found {len(accounts)} trading account(s)")

        if password:
            trade_service.unlock_trade(password=password)
            logger.info("Trade unlocked successfully. REAL account access enabled.")
        else:
            trade_service.unlock_trade(password_md5=password_md5)
            logger.info("Trade unlocked successfully (via MD5). REAL account access enabled.")
    except RuntimeError as e:
        logger.warning(
            f"Failed to unlock trade: {e}. "
            "REAL account access will not be available. "
            "Use unlock_trade tool to retry manually."
        )


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    """Manage moomoo connections lifecycle."""
    # Read OpenD connection settings from environment
    opend_host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    opend_port_raw = os.environ.get("MOOMOO_OPEND_PORT", "11111")
    opend_port = int(opend_port_raw) if opend_port_raw.isdigit() else 11111
    logger.info(f"Connecting to OpenD at {opend_host}:{opend_port}")

    moomoo_service = MoomooService(host=opend_host, port=opend_port)
    moomoo_service.connect()

    # Read security firm from environment (e.g., FUTUSG for Singapore, FUTUSECURITIES for HK)
    security_firm = os.environ.get("MOOMOO_SECURITY_FIRM")
    if security_firm:
        logger.info(f"Using security firm: {security_firm}")

    trade_service = TradeService(host=opend_host, port=opend_port, security_firm=security_firm)
    trade_service.connect()

    # Auto-unlock trade if password is configured in environment
    _auto_unlock_trade(trade_service)

    # Create market data service using the shared quote context
    market_data_service = MarketDataService(quote_ctx=moomoo_service.quote_ctx)

    try:
        yield AppContext(
            moomoo_service=moomoo_service,
            trade_service=trade_service,
            market_data_service=market_data_service,
        )
    finally:
        trade_service.close()
        moomoo_service.close()

mcp = FastMCP(
    "Moomoo Trading",
    lifespan=app_lifespan,
    dependencies=["moomoo-api", "pandas"],
)

# Import tools to register them
import moomoo_mcp.tools.system
import moomoo_mcp.tools.account
import moomoo_mcp.tools.market_data
import moomoo_mcp.tools.trading

def main():
    """Entry point for the MCP server.

    Supports both CLI flags and environment variables (CLI takes precedence).
    Defaults are unchanged from before (stdio transport, 127.0.0.1:8000) —
    existing stdio/localhost users see no behavior change.
    """
    parser = argparse.ArgumentParser(description="moomoo-api-mcp server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="Transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_HOST", "127.0.0.1"),
        help="Host to bind for sse/streamable-http transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", "8000")),
        help="Port to bind for sse/streamable-http transports (default: 8000)",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=os.environ.get("MCP_ALLOWED_HOSTS", ""),
        help="Comma-separated Host header values to accept when running "
             "behind a reverse proxy with a real domain (e.g. "
             "'example.com,127.0.0.1:8000'). Required if this server is "
             "reachable via anything other than localhost, or every request "
             "gets rejected with 421 Misdirected Request by FastMCP's "
             "default DNS-rebinding protection.",
    )
    parser.add_argument(
        "--allowed-origins",
        default=os.environ.get("MCP_ALLOWED_ORIGINS", ""),
        help="Comma-separated allowed Origin header values (e.g. "
             "'https://example.com'). See --allowed-hosts.",
    )
    args = parser.parse_args()

    mcp.settings.host = args.host
    mcp.settings.port = args.port
    if args.allowed_hosts:
        mcp.settings.transport_security = TransportSecuritySettings(
            allowed_hosts=[h.strip() for h in args.allowed_hosts.split(",")],
            allowed_origins=[o.strip() for o in args.allowed_origins.split(",")] if args.allowed_origins else [],
        )

    mcp.run(transport=args.transport)

if __name__ == "__main__":
    main()

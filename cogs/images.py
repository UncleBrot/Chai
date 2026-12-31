import asyncio
import io
import os
import sys

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

# Add root to sys path to allow importing utils
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils.image_worker import (
    ImageLimitError,
    MAX_DISCORD_FALLBACK_BYTES,
    MAX_PASSTHROUGH_BYTES,
    MAX_PROCESS_BYTES,
    is_gif_bytes,
    run_image_task_isolated,
)
from utils.r2 import upload_image_to_r2

QUEUE_WAIT_TIMEOUT_SECONDS = 15


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / 1024:.1f} KB"


async def download_image(url: str, max_bytes: int = MAX_PROCESS_BYTES) -> bytes:
    """Stream-download an image with a strict Content-Length and byte-count cap."""
    timeout = aiohttp.ClientTimeout(total=30, sock_read=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise ImageLimitError("Failed to download the image.")

            content_length = resp.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                size = int(content_length)
                if size > max_bytes:
                    raise ImageLimitError(
                        f"File is too large ({_format_size(size)}). "
                        f"Maximum allowed size is {max_bytes // (1024 * 1024)} MB."
                    )

            buf = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ImageLimitError(
                        f"File exceeds the {max_bytes // (1024 * 1024)} MB safety limit."
                    )
            return bytes(buf)


class ImagesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._img_log_channel_id: int | None = None
        self._process_semaphore = asyncio.Semaphore(1)

        raw = os.getenv("img_log_id")
        if raw and raw.isdigit():
            self._img_log_channel_id = int(raw)

        self.gif_ctx_menu = app_commands.ContextMenu(
            name="Convert to GIF",
            callback=self.gif_context_menu,
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
            allowed_contexts=app_commands.AppCommandContext(
                guild=True, dm_channel=True, private_channel=True
            ),
        )
        self.bot.tree.add_command(self.gif_ctx_menu)

    async def cog_unload(self):
        self.bot.tree.remove_command(self.gif_ctx_menu.name, type=self.gif_ctx_menu.type)

    async def _run_isolated(
        self, task: str, img_bytes: bytes, text: str | None = None
    ) -> tuple[io.BytesIO, str, bool]:
        """Serialize heavy Pillow jobs (1 at a time) inside a memory- and time-capped subprocess."""
        try:
            await asyncio.wait_for(
                self._process_semaphore.acquire(),
                timeout=QUEUE_WAIT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            raise ImageLimitError(
                "The image processor is currently busy with another request. Please try again in a few seconds."
            )

        try:
            return await asyncio.to_thread(run_image_task_isolated, task, img_bytes, text)
        finally:
            self._process_semaphore.release()

    async def _prepare_gif_output(self, img_bytes: bytes) -> tuple[io.BytesIO, str, bool]:
        """If the input is already a GIF (within MAX_PASSTHROUGH_BYTES), pass it straight through to R2.
        Otherwise enforce MAX_PROCESS_BYTES and convert safely in the isolated worker."""
        if is_gif_bytes(img_bytes):
            return io.BytesIO(img_bytes), "image.gif", True

        if len(img_bytes) > MAX_PROCESS_BYTES:
            raise ImageLimitError(
                f"Image is too large to convert ({_format_size(len(img_bytes))}). "
                f"Maximum size for conversion is {MAX_PROCESS_BYTES // (1024 * 1024)} MB."
            )

        return await self._run_isolated("gif", img_bytes)

    def _extract_image_from_message(self, msg: discord.Message) -> tuple[str, int | None]:
        if msg.attachments:
            att = msg.attachments[0]
            return att.url, att.size
        for embed in msg.embeds:
            if embed.image and embed.image.url:
                return embed.image.url, None
            if embed.thumbnail and embed.thumbnail.url:
                return embed.thumbnail.url, None
        raise ValueError("Could not find an image in that message.")

    async def get_replied_image_url(self, ctx: commands.Context) -> tuple[str, int | None]:
        if ctx.message.reference:
            replied_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
            return self._extract_image_from_message(replied_msg)
        if ctx.message.attachments:
            att = ctx.message.attachments[0]
            return att.url, att.size
        raise ValueError("You must reply to a message containing an image.")

    async def handle_image_upload(
        self,
        out_bytes: io.BytesIO,
        filename: str,
        is_animated: bool,
        title: str,
        author_name: str,
        send_func,
    ) -> str | None:
        raw_bytes = out_bytes.getvalue()
        size_label = _format_size(len(raw_bytes))

        try:
            content_type = "image/gif" if is_animated or filename.endswith(".gif") else "image/png"
            r2_url = await upload_image_to_r2(raw_bytes, filename, content_type)

            # Warm Cloudflare R2 edge cache without buffering large files back into RAM
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                    if len(raw_bytes) <= 2 * 1024 * 1024:
                        async with session.get(r2_url) as resp:
                            async for _ in resp.content.iter_chunked(64 * 1024):
                                pass
                    else:
                        async with session.head(r2_url):
                            pass
            except Exception:
                pass

            embed = discord.Embed(title=title)
            embed.set_image(url=r2_url)
            embed.set_footer(text=f"Requested by {author_name} | Size: {size_label}")
            msg = await send_func(embed=embed)

            # Deferred slash command responses (PATCH @original) can fail to unfurl a brand-new external URL
            # on the first try; re-editing the message triggers Discord to display the proxied image.
            if isinstance(msg, discord.Message) and msg.embeds:
                img = msg.embeds[0].image
                if not img or not img.proxy_url or not img.width:
                    await asyncio.sleep(1.0)
                    try:
                        await msg.edit(embed=embed)
                    except Exception:
                        pass

            return r2_url
        except Exception as e:
            print(f"R2 Upload Failed: {e}. Falling back to Discord attachment.")
            if len(raw_bytes) > MAX_DISCORD_FALLBACK_BYTES:
                raise ImageLimitError(
                    f"Cloud storage upload failed and the file ({size_label}) is too large "
                    f"for a direct Discord attachment fallback (max {MAX_DISCORD_FALLBACK_BYTES // (1024 * 1024)} MB)."
                )
            out_bytes.seek(0)
            discord_file = discord.File(fp=out_bytes, filename=filename)
            await send_func(content=f"Size: {size_label}", file=discord_file)
            return None

    async def _log_gif(
        self,
        user: discord.User | discord.Member,
        image_url: str | None,
        source: str,
        guild: discord.Guild | None = None,
        guild_id: int | None = None,
    ):
        if not self._img_log_channel_id:
            return
        channel = self.bot.get_channel(self._img_log_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self._img_log_channel_id)
            except Exception:
                return

        resolved_guild = guild or (self.bot.get_guild(guild_id) if guild_id else None)
        if resolved_guild:
            server_name = resolved_guild.name
            server_id = str(resolved_guild.id)
        elif guild_id:
            server_name = "External Server (User App)"
            server_id = str(guild_id)
        else:
            server_name = "Direct Messages"
            server_id = "DM"

        embed = discord.Embed(
            title="🖼️ Image Command Used",
            color=discord.Color.green(),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        embed.add_field(name="User", value=f"{user} ({user.mention})", inline=True)
        embed.add_field(name="User ID", value=f"`{user.id}`", inline=True)
        embed.add_field(name="Source", value=source, inline=True)
        embed.add_field(name="Server Name", value=server_name, inline=True)
        embed.add_field(name="Server ID", value=f"`{server_id}`", inline=True)
        if image_url:
            embed.set_image(url=image_url)
        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            pass

    @commands.command(name="caption")
    async def caption_prefix(self, ctx: commands.Context, *, text: str):
        """Captions a replied image with a white bar and text at the top."""
        try:
            if ctx.prefix and ctx.prefix.lower().startswith("hey"):
                lowered = text.lower()
                for filler in ("that ", "this ", "it "):
                    if lowered.startswith(filler):
                        text = text[len(filler):].strip()
                        break

            async with ctx.typing():
                image_url, reported_size = await self.get_replied_image_url(ctx)
                if reported_size is not None and reported_size > MAX_PROCESS_BYTES:
                    raise ImageLimitError(
                        f"File is too large to caption ({_format_size(reported_size)}). "
                        f"Maximum allowed size is {MAX_PROCESS_BYTES // (1024 * 1024)} MB."
                    )

                img_bytes = await download_image(image_url, max_bytes=MAX_PROCESS_BYTES)
                out_bytes, filename, is_animated = await self._run_isolated("caption", img_bytes, text)

                r2_url = await self.handle_image_upload(
                    out_bytes, filename, is_animated, "Captioned Image", ctx.author.display_name, ctx.send
                )
                source = "hey Jarvis caption" if (ctx.prefix and ctx.prefix.lower().startswith("hey")) else "!caption (prefix)"
                await self._log_gif(
                    ctx.author,
                    r2_url,
                    source,
                    guild=ctx.guild,
                    guild_id=ctx.guild.id if ctx.guild else None,
                )
        except Exception as e:
            await ctx.send(f"⚠️ Error: `{e}`")

    @app_commands.command(name="caption", description="Caption an uploaded image")
    @app_commands.describe(image="The image to caption", text="The text for the caption")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def caption_slash(self, interaction: discord.Interaction, image: discord.Attachment, text: str):
        try:
            await interaction.response.defer()
            if image.size > MAX_PROCESS_BYTES:
                raise ImageLimitError(
                    f"File is too large to caption ({_format_size(image.size)}). "
                    f"Maximum allowed size is {MAX_PROCESS_BYTES // (1024 * 1024)} MB."
                )

            img_bytes = await download_image(image.url, max_bytes=MAX_PROCESS_BYTES)
            out_bytes, filename, is_animated = await self._run_isolated("caption", img_bytes, text)

            async def followup_send(**kwargs):
                return await interaction.followup.send(**kwargs, wait=True)

            r2_url = await self.handle_image_upload(
                out_bytes, filename, is_animated, "Captioned Image", interaction.user.display_name, followup_send
            )
            await self._log_gif(
                interaction.user,
                r2_url,
                "/caption (slash)",
                guild=interaction.guild,
                guild_id=interaction.guild_id,
            )
        except Exception as e:
            await interaction.followup.send(f"⚠️ Error: `{e}`")

    @commands.command(name="gif", aliases=["clip"])
    async def gif_prefix(self, ctx: commands.Context, *, _args: str | None = None):
        """Converts a replied image to a GIF (supports `!gif` and `hey Jarvis clip that`)."""
        try:
            async with ctx.typing():
                image_url, reported_size = await self.get_replied_image_url(ctx)
                if reported_size is not None and reported_size > MAX_PASSTHROUGH_BYTES:
                    raise ImageLimitError(
                        f"File is too large ({_format_size(reported_size)}). "
                        f"Maximum allowed size is {MAX_PASSTHROUGH_BYTES // (1024 * 1024)} MB."
                    )

                img_bytes = await download_image(image_url, max_bytes=MAX_PASSTHROUGH_BYTES)
                out_bytes, filename, is_animated = await self._prepare_gif_output(img_bytes)

                r2_url = await self.handle_image_upload(
                    out_bytes, filename, is_animated, "GIF Conversion", ctx.author.display_name, ctx.send
                )
                source = "hey Jarvis clip that" if (ctx.prefix and ctx.prefix.lower().startswith("hey")) else "!gif (prefix)"
                await self._log_gif(
                    ctx.author,
                    r2_url,
                    source,
                    guild=ctx.guild,
                    guild_id=ctx.guild.id if ctx.guild else None,
                )
        except Exception as e:
            await ctx.send(f"⚠️ Error: `{e}`")

    @app_commands.command(name="gif", description="Convert an uploaded image to a GIF")
    @app_commands.describe(image="The image to convert")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def gif_slash(self, interaction: discord.Interaction, image: discord.Attachment):
        try:
            await interaction.response.defer()
            if image.size > MAX_PASSTHROUGH_BYTES:
                raise ImageLimitError(
                    f"File is too large ({_format_size(image.size)}). "
                    f"Maximum allowed size is {MAX_PASSTHROUGH_BYTES // (1024 * 1024)} MB."
                )

            img_bytes = await download_image(image.url, max_bytes=MAX_PASSTHROUGH_BYTES)
            out_bytes, filename, is_animated = await self._prepare_gif_output(img_bytes)

            async def followup_send(**kwargs):
                return await interaction.followup.send(**kwargs, wait=True)

            r2_url = await self.handle_image_upload(
                out_bytes, filename, is_animated, "GIF Conversion", interaction.user.display_name, followup_send
            )
            await self._log_gif(
                interaction.user,
                r2_url,
                "/gif (slash)",
                guild=interaction.guild,
                guild_id=interaction.guild_id,
            )
        except Exception as e:
            await interaction.followup.send(f"⚠️ Error: `{e}`")

    async def gif_context_menu(self, interaction: discord.Interaction, message: discord.Message):
        try:
            await interaction.response.defer()
            image_url, reported_size = self._extract_image_from_message(message)
            if reported_size is not None and reported_size > MAX_PASSTHROUGH_BYTES:
                raise ImageLimitError(
                    f"File is too large ({_format_size(reported_size)}). "
                    f"Maximum allowed size is {MAX_PASSTHROUGH_BYTES // (1024 * 1024)} MB."
                )

            img_bytes = await download_image(image_url, max_bytes=MAX_PASSTHROUGH_BYTES)
            out_bytes, filename, is_animated = await self._prepare_gif_output(img_bytes)

            async def followup_send(**kwargs):
                return await interaction.followup.send(**kwargs, wait=True)

            r2_url = await self.handle_image_upload(
                out_bytes, filename, is_animated, "GIF Conversion", interaction.user.display_name, followup_send
            )
            await self._log_gif(
                interaction.user,
                r2_url,
                "Convert to GIF (Context Menu)",
                guild=interaction.guild,
                guild_id=interaction.guild_id,
            )
        except Exception as e:
            await interaction.followup.send(f"⚠️ Error: `{e}`")


async def setup(bot: commands.Bot):
    await bot.add_cog(ImagesCog(bot))

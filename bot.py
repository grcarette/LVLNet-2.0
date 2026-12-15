import discord
from discord.ext import commands
import os
from dotenv import load_dotenv

from handlers.data_handler import DataHandler
from handlers.imgur_handler import ImgurHandler
from handlers.ui_handler import UIHandler
from handlers.reaction_handler import ReactionHandler
from handlers.level_handler import LevelHandler
from handlers.log_handler import LogHandler

class LVLNetBot(commands.Bot):
    def __init__(self, command_prefix, intents):
        super().__init__(command_prefix=command_prefix, intents=intents)

        self.dh = DataHandler(self)
        self.ih = ImgurHandler(self)
        self.uh = UIHandler(self)
        self.rh = ReactionHandler(self)
        self.lh = LevelHandler(self)
        self.logh = LogHandler(self)

        self.level_sharing_channel_id = int(os.getenv('LEVEL_SHARING_CHANNEL_ID'))

    async def setup_hook(self):
        await self.load_extension("cogs.level_cog")
        await self.load_extension("cogs.forum_queue")   # posts public levels uploaded from the game
        GUILD = discord.Object(id=int(os.getenv('GUILD_ID')))
        self.tree.copy_global_to(guild=GUILD)
        await self.tree.sync(guild=GUILD)

    async def on_ready(self):
        # The bot is now a member of multiple servers, so guilds[0] is no longer
        # reliably the main one. Pin self.guild to the configured main server —
        # that's where the posting UI (level-sharing buttons) and the logs live.
        # The forum mirroring itself loops over self.guilds and does not rely on
        # this value.
        main_guild_id = int(os.getenv('GUILD_ID'))
        self.guild = self.get_guild(main_guild_id) or self.guilds[0]
        print("Bot initialized")

        level_sharing_channel_id = int(os.getenv('LEVEL_SHARING_CHANNEL_ID'))
        await self.uh.initialize(level_sharing_channel_id)

if __name__ == "__main__":
    load_dotenv()
    # No privileged intents (members / message_content / presences): everything
    # runs through slash commands and components, which don't need them.
    intents = discord.Intents.default()

    intents.messages = True
    intents.guilds = True
    intents.reactions = True

    # There are no prefix commands; when_mentioned stops discord.py warning at
    # startup that the message content intent is missing.
    bot = LVLNetBot(command_prefix=commands.when_mentioned, intents=intents)
    bot.run(os.getenv("DISCORD_TOKEN"))
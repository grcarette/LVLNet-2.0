import motor.motor_asyncio
import os  

class DataHandler:
    def __init__(self, bot, db_name="LVLNet2"):
        self.bot = bot
        
        mongo_uri = os.getenv("MONGO_URI", "mongodb://localhost:27017")
        self.client = motor.motor_asyncio.AsyncIOMotorClient(mongo_uri)
        self.db = self.client[db_name]
        self.level_collection = self.db['levels']
        self.user_collection = self.db['users']

    async def add_level(self, level_data):
        query = {
            'code': level_data['code']
        }
        level = await self.level_collection.find_one(query)
        if level:
            return False 

        for user_id in level_data['creators']:
            username = await self.get_username(user_id)
            await self.register_user(user_id, username)

        result = await self.level_collection.insert_one(level_data)
        return result.inserted_id

    async def remove_level(self, level_code):
        result = await self.level_collection.delete_one({'code': level_code})
        return result.deleted_count

    async def get_level(self, level_code):
        level = await self.level_collection.find_one({'code': level_code})
        return level

    async def get_random_levels(self, number=1, tournament_legal=True):
        query = {'hidden': {'$ne': True}}
        if tournament_legal:
            query['tournament_legal'] = True

        if number > 5:
            number = 5

        pipeline = [
            {'$match': query},
            {'$sample': {'size': number}},
        ]
        levels = []
        async for level in self.level_collection.aggregate(pipeline):
            levels.append(level)
        return levels

    async def update_level(self, level_code, update_data):
        if 'creators' in update_data:
            for user_id in update_data['creators']:
                username = await self.get_username(user_id)
                await self.register_user(user_id, username)

        result = await self.level_collection.update_one(
            {'code': level_code},
            {'$set': update_data},
        )
        return result.modified_count

    async def attach_posts_to_level(self, level_code, posts):
        """Store the list of forum threads created for this level across every
        server it was mirrored to. Each entry is a dict of
        {guild_id, channel_id, thread_id}. Replaces the old single-thread
        'forum_post_id' field; remove_level reads both shapes for back-compat.
        False when the level was removed or hidden while it was being posted."""
        result = await self.level_collection.update_one(
            {'code': level_code, 'hidden': {'$ne': True}},
            {'$set': {'forum_posts': posts}}
        )
        return result.matched_count > 0

    async def set_tourney_legality(self, level_code, is_legal):
        result = await self.level_collection.update_one(
            {
                'code': level_code,
                'mode': 'party'
            },
            {
                '$set': {'tournament_legal': is_legal}
            }
        )
        await self.bot.logh.log_legality(level_code, is_legal)
        return result.modified_count

    async def register_user(self, discord_id, username):
        query = {
            'discord_id': discord_id
        }
        user = await self.user_collection.find_one(query)
        if user:
            return

        data = {
            'discord_id': discord_id,
            'username': username
        }
        result = await self.user_collection.insert_one(data)
        await self.bot.logh.log_user(username, discord_id)
        return result.inserted_id

    async def get_username(self, discord_id):
        query = {
            'discord_id': discord_id
        }
        user_data = await self.user_collection.find_one(query)

        if user_data:
            return user_data['username']

        try:
            user = await self.bot.fetch_user(int(discord_id))
            username = user.display_name

            result = await self.register_user(discord_id, username)
            
            return username
        except Exception as e:
            await self.bot.logh.log_user_not_found(discord_id)
            return 'Unknown User'

    async def name_seeded_user(self):
        """A creator LVLNet credited through their linked game (api/links.py) starts with their name in the game,
        marked `seeded`: gives one of them their Discord name, as everybody else has. Once, whatever Discord says."""
        user = await self.user_collection.find_one({'seeded': True})
        if user is None:
            return None
        username = user['username']
        try:
            username = (await self.bot.fetch_user(int(user['discord_id']))).display_name
        except Exception as e:
            print(f"[creators] no Discord name for {user['discord_id']}: {type(e).__name__}")
        await self.user_collection.update_one(
            {'_id': user['_id']},
            {'$set': {'username': username}, '$unset': {'seeded': ''}},
        )
        return username

    async def register_all_users(self):
        all_creator_ids = await self.db.levels.distinct("creators")
        existing_users = await self.db.users.distinct("discord_id")
        existing_set = set(existing_users)

        new_ids = [uid for uid in all_creator_ids if uid not in existing_set]

        for discord_id in new_ids:
            username = await self.get_username(discord_id)
            if username:
                await self.register_user(discord_id, username)

    async def add_creators(self, level_code, new_creator_ids):
        await self.level_collection.update_one(
            {'code': level_code},
            {'$addToSet': {'creators': {'$each': new_creator_ids}}}
        )
        for user_id in new_creator_ids:
            username = await self.get_username(user_id)
            await self.register_user(user_id, username)
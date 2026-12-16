-- 1. Enable pgvector for semantic search
create extension if not exists vector;

-- 2. Table for Links, Notes, Photos, Videos
create table if not exists memories (
  id uuid default gen_random_uuid() primary key,
  content_type text not null, -- 'link', 'note', 'photo', 'video'
  title text,
  summary text not null,
  url text,
  telegram_file_id text,      -- Free storage hack: Telegram server ka file_id
  category text,
  status text default 'pending',
  embedding vector(768),      -- Gemini text-embedding-004 dimension
  created_at timestamptz default now()
);

-- 3. Table for exact Shopping / To-Do Lists
create table if not exists shopping_list (
  id uuid default gen_random_uuid() primary key,
  item text not null,
  status text default 'pending', -- 'pending' | 'done'
  created_at timestamptz default now()
);

-- 4. Vector search function
create or replace function match_memories (
  query_embedding vector(768),
  match_threshold float,
  match_count int
)
returns table (
  id uuid,
  content_type text,
  title text,
  summary text,
  url text,
  telegram_file_id text,
  category text,
  similarity float
)
language sql stable
as $$
  select
    memories.id,
    memories.content_type,
    memories.title,
    memories.summary,
    memories.url,
    memories.telegram_file_id,
    memories.category,
    1 - (memories.embedding <=> query_embedding) as similarity
  from memories
  where 1 - (memories.embedding <=> query_embedding) > match_threshold
  order by similarity desc
  limit match_count;
$$;
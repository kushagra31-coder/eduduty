import { createClient } from '@supabase/supabase-js'

// We will use local dev credentials later when Docker is up.
const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL || 'http://localhost:54321'
const supabaseAnonKey =
  process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY ||
  process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY ||
  'your-anon-key'

export const supabase = createClient(supabaseUrl, supabaseAnonKey)

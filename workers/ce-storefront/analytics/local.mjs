import { query } from './binding.mjs';
export default {fetch(request, env) { return query(env.ANALYTICS, request); }};

import { readFile } from 'node:fs/promises';
import { build } from 'esbuild';
import { compile } from 'svelte/compiler';

await build({
    entryPoints: ['demo-svelte.js'],
    outfile: '../static/demos/widget-spike/svelte.js',
    bundle: true,
    minify: true,
    format: 'iife',
    plugins: [{
        name: 'svelte',
        setup(builder) {
            builder.onLoad({ filter: /\.svelte$/ }, async ({ path }) => {
                const source = await readFile(path, 'utf8');
                const { js, warnings } = compile(source, { filename: path, generate: 'client' });
                return {
                    contents: js.code,
                    warnings: warnings.map(({ message }) => ({ text: message })),
                };
            });
        },
    }],
});

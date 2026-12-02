# Okala Agent Assessment Frontend

The frontend is a Next.js application.

## Run Locally

Prerequisites: Node.js 22 or later.

1. Install dependencies with `npm ci`.
2. Copy `.env.example` to `.env.local` and adjust the backend and agent-service URLs if needed.
3. Start the development server with `npm run dev`.

The application is available at `http://localhost:3000`.

## Production

Build with `npm run build` and start with `npm run start`. The repository Docker configuration uses Next.js standalone output.

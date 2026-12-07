import { SuperMemoryPage } from '#/features/workbench/super-memory/page'
import { createFileRoute } from '@tanstack/react-router'

export const Route = createFileRoute('/super-memory')({
  component: SuperMemoryPage,
})

Rails.application.routes.draw do
  mount Sidekiq::Web, at: "/sidekiq"

  concern :commentable do
    resources :notes, only: [:index]
  end

  resources :tickets, only: [:show], concerns: :commentable

  constraints(->(req) { req.subdomain == "beta" }) do
    get "/beta", to: "beta#home"
  end

  with_options constraints: ->(req) { req.format.html? } do
    get "/feed", to: "feed#show"
  end

  get "/#{PREFIX}/x", to: "tickets#show"
  match "/anything", to: "tickets#show", via: :all
  devise_for :users
  resources :reports, only: ONLY_ACTIONS
  get "/rack", to: StatusApp
  get "/proc", to: ->(env) { [200, {}, ["ok"]] }
end

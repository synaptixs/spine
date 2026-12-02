Rails.application.routes.draw do
  root "home#index"

  resources :posts, only: [:index, :show] do
    resources :comments, only: [:create]
    member do
      post :publish
    end
    collection do
      get :search
    end
  end

  resource :profile, only: [:show, :update]

  resources :boards, only: [] do
    resources :cards, only: [:show, :create], shallow: true
  end

  namespace :admin do
    resources :users, except: [:index, :show, :new, :edit, :destroy]
    get "stats", to: "dashboard#stats"
    draw :reports
  end

  scope module: :api, path: "api" do
    get "status" => "health#show"
  end

  get "/about", to: redirect("/pages/about")
  get "/terms", to: "pages#terms"
  match "/ping", to: "health#ping", via: [:get, :post]
  get "/posts/:id/raw", to: "posts#raw"
  get "/posts/:id/raw", to: "posts#duplicate"
end

namespace :reports do
  resources :exports, only: [:index, :show], param: :token, path: "downloads"
end
